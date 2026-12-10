from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import sentry_sdk
from asyncpg.exceptions import (
    CharacterNotInRepertoireError,
    ConnectionDoesNotExistError,
    StringDataRightTruncationError,
    UndefinedColumnError,
)
from asyncpg.exceptions import DataError as AsyncpgDataError
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sentry_sdk.client import Client
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event, Hint
from sqlalchemy import create_engine
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.pool import QueuePool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from temporalio import workflow
from temporalio.converter import DataConverter
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutType
from temporalio.exceptions import CancelledError as TemporalCancelledError
from temporalio.exceptions import TimeoutError as TemporalTimeoutError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment
from temporalio.worker import (
    ExecuteWorkflowInput,
    WorkflowInboundInterceptor,
    WorkflowInterceptorClassInput,
)

from tracecat.agent.diagnostics import LLMErrorDiagnostics
from tracecat.agent.error_policy import (
    agent_executor_unclassified,
    invalid_agent_configuration,
    user_agent_execution_failed,
)
from tracecat.agent.sandbox.llm_proxy import (
    LLMProxyError,
    LLMRoute,
    LLMRoutingPlan,
    LLMSocketProxy,
)
from tracecat.api.common import (
    auth_pool_exhausted_exception_handler,
    database_exception_handler,
    generic_exception_handler,
    temporal_rpc_exception_handler,
)
from tracecat.auth.credentials import _authenticate_executor
from tracecat.db.exceptions import AuthPoolExhaustedError
from tracecat.dsl import interceptor as interceptor_module
from tracecat.dsl.interceptor import (
    RuntimeErrorAttributionInterceptor,
    _RuntimeErrorAttributionWorkflowInterceptor,
)
from tracecat.exceptions import EntitlementRequired, ScopeDeniedError
from tracecat.executor.action_gateway import app as gateway_module
from tracecat.logger import logger
from tracecat.observability import sentry as sentry_module
from tracecat.observability.otel import (
    _sanitize_server_span,
    initialize_platform_tracing,
    instrument_fastapi_app,
    shutdown_platform_tracing,
)
from tracecat.observability.sentry import (
    SentryTag,
    WorkflowFailureEventContext,
    _sanitize_platform_event,
    capture_activity_failure,
    capture_api_background_task_failure,
    capture_api_exception,
    capture_platform_failure,
    initialize_api_sentry,
    initialize_executor_sentry,
    initialize_worker_sentry,
    initialize_worker_sentry_from_environment,
)
from tracecat.observability.types import AlertPriority
from tracecat.query.errors import TracecatQueryOverflowError, TracecatQueryTimeoutError
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.temporal.errors import (
    activity_error_boundary,
    application_error_from_classification,
    build_error_transport_detail,
    extract_error_capture,
    raise_wrapped_application_error,
)
from tracecat.workflow.executions.enums import TriggerType

_SENSITIVE_VALUE = "synthetic-sensitive-workflow-payload"


@dataclass(frozen=True, slots=True)
class _WorkflowInfo:
    run_id: str = "00000000-0000-4000-8000-000000000001"
    workflow_type: str = "DSLWorkflow"
    attempt: int = 1


class _RaisingInbound(WorkflowInboundInterceptor):
    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def execute_workflow(self, input: ExecuteWorkflowInput) -> Any:
        del input
        raise self._error


class _InMemoryTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[Event] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        if event := envelope.get_event():
            self.events.append(event)


class _TestWorkflow:
    pass


async def _run_workflow() -> None:
    return None


def _activity_error_from_cancellation() -> ActivityError:
    try:
        raise ActivityError(
            "Synthetic activity cancellation",
            scheduled_event_id=1,
            started_event_id=2,
            identity="test-executor",
            activity_type="execute_action_activity",
            activity_id="synthetic-activity-id",
            retry_state=None,
        ) from TemporalCancelledError("activity cancelled")
    except ActivityError as error:
        return error


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Event]]:
    monkeypatch.setattr(sentry_module.config, "TRACECAT__SERVICE_NAME", "worker")
    transport = _InMemoryTransport()
    initialize_worker_sentry(
        dsn="https://public@example.com/1",
        environment="test-eu",
        release="tracecat@test",
        transport=transport,
    )
    yield transport.events
    sentry_sdk.flush()
    sentry_sdk.init(
        dsn=None,
        default_integrations=False,
        auto_enabling_integrations=False,
    )


@pytest.fixture
def api_sentry_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Event]]:
    monkeypatch.setattr(sentry_module.config, "TRACECAT__SERVICE_NAME", "api")
    transport = _InMemoryTransport()
    initialize_api_sentry(
        dsn="https://public@example.com/1",
        environment="test-eu",
        release="tracecat@test",
        transport=transport,
    )
    yield transport.events
    sentry_sdk.flush()
    sentry_sdk.init(
        dsn=None,
        default_integrations=False,
        auto_enabling_integrations=False,
    )


@pytest.fixture
def executor_sentry_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Event]]:
    monkeypatch.setattr(sentry_module.config, "TRACECAT__SERVICE_NAME", "executor")
    transport = _InMemoryTransport()
    initialize_executor_sentry(
        dsn="https://public@example.com/1",
        environment="test-eu",
        release="tracecat@test",
        transport=transport,
    )
    yield transport.events
    sentry_sdk.flush()
    sentry_sdk.init(
        dsn=None,
        default_integrations=False,
        auto_enabling_integrations=False,
    )


@pytest.fixture
def workflow_runtime(monkeypatch: pytest.MonkeyPatch) -> _WorkflowInfo:
    info = _WorkflowInfo()
    monkeypatch.setattr(workflow, "info", lambda: cast(workflow.Info, info))
    monkeypatch.setattr(workflow.unsafe, "is_replaying", lambda: False)
    monkeypatch.setattr(workflow, "patched", lambda _: True)
    monkeypatch.setattr(workflow, "upsert_search_attributes", lambda _: None)
    monkeypatch.setattr(
        interceptor_module,
        "get_trigger_type",
        lambda _: TriggerType.MANUAL,
    )
    return info


def _workflow_input() -> ExecuteWorkflowInput:
    return ExecuteWorkflowInput(
        type=_TestWorkflow,
        run_fn=_run_workflow,
        args=(),
        headers={},
    )


def test_sentry_keeps_only_the_shutdown_flush_integration(
    sentry_events: list[Event],
) -> None:
    del sentry_events

    client = cast(Client, sentry_sdk.get_client())
    integrations = cast(Mapping[str, object], client.integrations)

    assert client.get_integration(AtexitIntegration) is not None
    assert set(integrations) == {AtexitIntegration.identifier}


@pytest.mark.parametrize("dsn", [None, ""])
def test_sentry_environment_bootstrap_is_disabled_without_dsn(
    monkeypatch: pytest.MonkeyPatch,
    dsn: str | None,
) -> None:
    if dsn is None:
        monkeypatch.delenv("SENTRY_DSN", raising=False)
    else:
        monkeypatch.setenv("SENTRY_DSN", dsn)
    initializer = Mock()
    monkeypatch.setattr(sentry_module, "initialize_worker_sentry", initializer)

    initialize_worker_sentry_from_environment()
    initializer.assert_not_called()


def test_sentry_environment_bootstrap_initializes_shared_worker_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.com/1")
    monkeypatch.setattr(sentry_module, "APP_VERSION", "1.2.3")
    monkeypatch.setattr(sentry_module.config, "TRACECAT__APP_ENV", "production")
    monkeypatch.setattr(
        sentry_module.config,
        "TEMPORAL__CLUSTER_NAMESPACE",
        "eu-cloud",
    )
    monkeypatch.setattr(
        sentry_module.config,
        "SENTRY_ENVIRONMENT_OVERRIDE",
        None,
    )
    monkeypatch.setattr(sentry_module.config, "TRACECAT__SERVICE_NAME", "worker")
    initializer = Mock()
    monkeypatch.setattr(sentry_module, "initialize_worker_sentry", initializer)

    initialize_worker_sentry_from_environment()
    initializer.assert_called_once_with(
        dsn="https://public@example.com/1",
        environment="production-eu-cloud",
        release="tracecat@1.2.3",
    )


def test_sentry_environment_bootstrap_failure_does_not_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.com/1")
    initializer = Mock(side_effect=RuntimeError("synthetic initialization failure"))
    warning = Mock()
    monkeypatch.setattr(sentry_module, "initialize_worker_sentry", initializer)
    monkeypatch.setattr(sentry_module.logger, "warning", warning)

    initialize_worker_sentry_from_environment()

    warning.assert_called_once_with(
        "Failed to initialize Sentry; continuing without telemetry",
        reporting_error_type="RuntimeError",
    )


def test_sentry_contexts_are_filtered_by_context_and_field() -> None:
    event = cast(
        Event,
        {
            "tags": {SentryTag.ERROR_OWNER.value: "platform"},
            "contexts": {
                "runtime": {
                    "name": "CPython",
                    "version": "3.12.8",
                    "build": _SENSITIVE_VALUE,
                },
                "tracecat_workflow": {
                    "run_id": "00000000-0000-4000-8000-000000000001",
                    "type": "DSLWorkflow",
                    "attempt": 1,
                    "trigger_type": "manual",
                    "payload": _SENSITIVE_VALUE,
                },
                "unreviewed": {"value": _SENSITIVE_VALUE},
            },
        },
    )

    sanitized = _sanitize_platform_event(event, cast(Hint, {}))

    assert sanitized is not None
    assert "contexts" in sanitized
    assert sanitized["contexts"] == {
        "runtime": {"name": "CPython", "version": "3.12.8"},
        "tracecat_workflow": {
            "run_id": "00000000-0000-4000-8000-000000000001",
            "type": "DSLWorkflow",
            "attempt": 1,
            "trigger_type": "manual",
        },
    }
    assert _SENSITIVE_VALUE not in json.dumps(sanitized)


def test_sentry_event_allowlist_drops_unknown_payload_fields() -> None:
    event = cast(
        Event,
        {
            "fingerprint": ["tracecat-runtime-v1"],
            "message": _SENSITIVE_VALUE,
            "logentry": {"message": _SENSITIVE_VALUE},
            "threads": {
                "values": [
                    {"stacktrace": {"frames": [{"vars": {"token": _SENSITIVE_VALUE}}]}}
                ]
            },
            "stacktrace": {"vars": {"token": _SENSITIVE_VALUE}},
            "transaction": _SENSITIVE_VALUE,
            "unknown": {"payload": _SENSITIVE_VALUE},
            "tags": {SentryTag.ERROR_OWNER.value: "platform"},
            "contexts": {},
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "module": "builtins",
                        "value": _SENSITIVE_VALUE,
                        "unknown": _SENSITIVE_VALUE,
                        "stacktrace": {
                            "frames": [
                                {
                                    "filename": "workflow.py",
                                    "function": "run",
                                    "module": "tracecat.dsl.workflow",
                                    "lineno": 42,
                                    "colno": 7,
                                    "in_app": True,
                                    "abs_path": _SENSITIVE_VALUE,
                                    "context_line": _SENSITIVE_VALUE,
                                    "vars": {"token": _SENSITIVE_VALUE},
                                }
                            ],
                            "registers": {"secret": _SENSITIVE_VALUE},
                        },
                        "mechanism": {
                            "type": "generic",
                            "handled": False,
                            "synthetic": False,
                            "data": {"secret": _SENSITIVE_VALUE},
                            "description": _SENSITIVE_VALUE,
                        },
                    }
                ]
            },
        },
    )

    sanitized = _sanitize_platform_event(event, cast(Hint, {}))

    assert sanitized is not None
    assert sanitized is not event
    assert set(sanitized) == {"contexts", "exception", "fingerprint", "tags"}
    exception = sanitized.get("exception")
    assert exception == {
        "values": [
            {
                "type": "RuntimeError",
                "module": "builtins",
                "value": "Tracecat platform failure (unclassified)",
                "stacktrace": {
                    "frames": [
                        {
                            "filename": "workflow.py",
                            "function": "run",
                            "module": "tracecat.dsl.workflow",
                            "lineno": 42,
                            "colno": 7,
                            "in_app": True,
                        }
                    ]
                },
                "mechanism": {
                    "type": "generic",
                    "handled": False,
                    "synthetic": False,
                },
            }
        ]
    }
    assert _SENSITIVE_VALUE not in json.dumps(sanitized)


@pytest.mark.anyio
async def test_marker_free_history_preserves_original_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workflow, "patched", lambda _: False)
    raw_error = RuntimeError("Legacy workflow failure")
    configured = RuntimeErrorAttributionInterceptor()
    inbound_class = configured.workflow_interceptor_class(
        cast(WorkflowInterceptorClassInput, object())
    )

    assert inbound_class is _RuntimeErrorAttributionWorkflowInterceptor
    inbound = inbound_class(_RaisingInbound(raw_error))
    with pytest.raises(RuntimeError) as raised:
        await inbound.execute_workflow(_workflow_input())

    assert raised.value is raw_error


@pytest.mark.anyio
async def test_unclassified_platform_failure_is_attributed_then_captured_once(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    raw_error = RuntimeError(_SENSITIVE_VALUE)
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(
        _RaisingInbound(raw_error)
    )

    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert "exception" in event
    exception = event["exception"]
    assert "values" in exception
    assert exception["values"][-1]["type"] == "RuntimeError"
    assert "fingerprint" in event
    assert event["fingerprint"] == [
        "tracecat-runtime-v1",
        RuntimeErrorKind.RUNTIME_UNCLASSIFIED.value,
        "{{ default }}",
    ]
    assert "tags" in event
    assert event["tags"] == {
        SentryTag.ALERT_PRIORITY.value: "urgent",
        SentryTag.SERVICE_NAME.value: "worker",
        SentryTag.WORKFLOW_ATTEMPT.value: "1",
        SentryTag.WORKFLOW_TYPE.value: "DSLWorkflow",
        SentryTag.ERROR_CAUSE_TYPE.value: "RuntimeError",
        SentryTag.ERROR_KIND.value: RuntimeErrorKind.RUNTIME_UNCLASSIFIED.value,
        SentryTag.ERROR_OWNER.value: "platform",
        SentryTag.ERROR_RETRY_DISPOSITION.value: "non_retryable",
        SentryTag.TRIGGER_TYPE.value: "manual",
    }
    assert "contexts" in event
    assert event["contexts"]["tracecat_workflow"] == {
        "attempt": 1,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "trigger_type": "manual",
        "type": "DSLWorkflow",
    }
    assert set(event["contexts"]) <= {"runtime", "tracecat_workflow"}
    assert not {"breadcrumbs", "extra", "request", "user"} & event.keys()
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize("priority", list(AlertPriority))
@pytest.mark.parametrize("level", ["warning", "error"])
def test_handled_api_capture_keeps_priority_independent_of_severity(
    api_sentry_events: list[Event],
    priority: AlertPriority,
    level: Literal["warning", "error"],
) -> None:
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = [_SENSITIVE_VALUE]
        capture_api_exception(
            ValueError(_SENSITIVE_VALUE), priority=priority, level=level
        )
    sentry_sdk.flush()

    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert event.get("level") == level
    assert event.get("tags", {}).get(SentryTag.ALERT_PRIORITY) == priority
    if priority is AlertPriority.LOW:
        assert event.get("fingerprint") == ["tracecat-api-triage-v1", "{{ default }}"]
    else:
        assert "fingerprint" not in event
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize(
    "priority", [None, "low", "urgent", "invalid-private-value", 1]
)
def test_api_alert_priority_is_bounded_and_defaults_to_urgent(
    api_sentry_events: list[Event], priority: str | int | None
) -> None:
    with sentry_sdk.new_scope() as scope:
        if priority is not None:
            scope.set_tag(SentryTag.ALERT_PRIORITY.value, priority)
        sentry_sdk.capture_exception(RuntimeError("Synthetic failure"))
    sentry_sdk.flush()

    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert event.get("tags", {}).get(SentryTag.ALERT_PRIORITY) == (
        "low" if priority == "low" else "urgent"
    )
    assert "invalid-private-value" not in json.dumps(event)


@pytest.mark.parametrize(
    ("kind", "expected_priority"),
    [
        (RuntimeErrorKind.WORKFLOW_DEFINITION_NOT_FOUND, "low"),
        (RuntimeErrorKind.RUNTIME_UNCLASSIFIED, "urgent"),
    ],
)
def test_runtime_alert_priority_is_owned_by_code(
    sentry_events: list[Event], kind: RuntimeErrorKind, expected_priority: str
) -> None:
    error = RuntimeError("Synthetic failure")
    classification = RuntimeErrorClassification.platform(
        kind=kind,
        message="Synthetic failure",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    capture_platform_failure(
        error,
        classification,
        WorkflowFailureEventContext(
            run_id="00000000-0000-4000-8000-000000000001",
            workflow_type="DSLWorkflow",
            attempt=1,
            trigger_type="manual",
        ),
    )
    ActivityEnvironment().run(capture_activity_failure, error, classification)
    sentry_sdk.flush()

    assert len(sentry_events) == 2
    assert all(
        event.get("tags", {}).get(SentryTag.ALERT_PRIORITY) == expected_priority
        for event in sentry_events
    )


def test_fastapi_integration_captures_sanitized_unhandled_request_failure(
    api_sentry_events: list[Event],
) -> None:
    app = FastAPI()

    async def failing_route(item_id: str) -> None:
        raise RuntimeError(f"{_SENSITIVE_VALUE}:{item_id}")

    async def generic_error_handler(request: Request, error: Exception) -> JSONResponse:
        del request, error
        return JSONResponse({"detail": "Internal server error"}, status_code=500)

    app.add_api_route("/items/{item_id}", failing_route, methods=["GET"])
    app.add_exception_handler(Exception, generic_error_handler)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(f"/items/{_SENSITIVE_VALUE}?token={_SENSITIVE_VALUE}")
    sentry_sdk.flush()

    assert response.status_code == 500
    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert "tags" in event
    assert event["tags"] == {
        SentryTag.ALERT_PRIORITY.value: "urgent",
        SentryTag.API_METHOD.value: "GET",
        SentryTag.API_ROUTE.value: "/items/{item_id}",
        SentryTag.SERVICE_NAME.value: "api",
        SentryTag.ERROR_OWNER.value: "platform",
        SentryTag.COMPONENT.value: "api",
    }
    assert "contexts" in event
    contexts = event["contexts"]
    assert contexts["tracecat_api_request"] == {
        "method": "GET",
        "route": "/items/{item_id}",
    }
    assert set(contexts) <= {"runtime", "tracecat_api_request"}
    assert event.get("transaction") == "/items/{item_id}"
    assert "transaction_info" not in event
    assert "fingerprint" not in event
    assert "exception" in event
    assert "values" in event["exception"]
    assert event["exception"]["values"][-1]["value"] == "Tracecat API failure"
    assert not {"breadcrumbs", "extra", "request", "user"} & event.keys()
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize(
    ("orig", "status_code", "event_count"),
    [
        (CharacterNotInRepertoireError("null byte"), 422, 0),
        (StringDataRightTruncationError("too long"), 422, 0),
        (AsyncpgDataError("surrogate"), 422, 0),
        (UndefinedColumnError("server bug"), 500, 1),
    ],
)
def test_database_data_errors_return_422_without_paging(
    api_sentry_events: list[Event],
    orig: Exception,
    status_code: int,
    event_count: int,
) -> None:
    app = FastAPI()

    async def failing_route() -> None:
        raise DBAPIError("private SQL", {}, orig)

    app.add_api_route("/boom", failing_route, methods=["GET"])
    app.add_exception_handler(Exception, generic_exception_handler)
    app.add_exception_handler(DBAPIError, database_exception_handler)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")
    sentry_sdk.flush()

    assert response.status_code == status_code
    assert len(api_sentry_events) == event_count
    if status_code == 422:
        assert response.json() == {
            "detail": "Request contains a value that cannot be stored"
        }


def test_fastapi_integration_removes_unmatched_request_credentials(
    api_sentry_events: list[Event],
) -> None:
    app = FastAPI()

    async def failing_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        del request, call_next
        raise RuntimeError(_SENSITIVE_VALUE)

    app.middleware("http")(failing_middleware)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(
            f"{_SENSITIVE_VALUE}-method",
            f"/webhooks/workflow-id/{_SENSITIVE_VALUE}",
        )
    sentry_sdk.flush()

    assert response.status_code == 500
    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert event.get("transaction") == "unmatched"
    assert "transaction_info" not in event
    tags = event.get("tags")
    assert tags is not None
    assert tags[SentryTag.API_METHOD.value] == "UNKNOWN"
    assert tags[SentryTag.API_ROUTE.value] == "unmatched"
    assert _SENSITIVE_VALUE not in json.dumps(event)


def test_api_sentry_configuration_enables_only_framework_and_flush_integrations(
    api_sentry_events: list[Event],
) -> None:
    del api_sentry_events

    client = cast(Client, sentry_sdk.get_client())
    integrations = cast(Mapping[str, object], client.integrations)

    assert set(integrations) == {
        AtexitIntegration.identifier,
        FastApiIntegration.identifier,
        StarletteIntegration.identifier,
    }


def test_fastapi_integration_does_not_capture_handled_http_error(
    api_sentry_events: list[Event],
) -> None:
    app = FastAPI()

    async def expected_http_error() -> None:
        raise HTTPException(status_code=503, detail="expected unavailable response")

    app.add_api_route("/expected", expected_http_error, methods=["GET"])

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/expected")
    sentry_sdk.flush()

    assert response.status_code == 503
    assert api_sentry_events == []


def test_service_task_failure_emits_only_stable_task_name(
    api_sentry_events: list[Event],
) -> None:
    error = RuntimeError(_SENSITIVE_VALUE)

    capture_api_background_task_failure(
        error,
        task_name="platform_registry_sync",
    )
    sentry_sdk.flush()

    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert "tags" in event
    assert event["tags"][SentryTag.SERVICE_NAME.value] == "api"
    assert event["tags"][SentryTag.SERVICE_TASK_NAME.value] == (
        "platform_registry_sync"
    )
    assert "contexts" in event
    assert event["contexts"]["tracecat_service_task"] == {
        "name": "platform_registry_sync"
    }
    assert set(event["tags"]) == {
        SentryTag.ALERT_PRIORITY.value,
        SentryTag.ERROR_OWNER.value,
        SentryTag.COMPONENT.value,
        SentryTag.SERVICE_NAME.value,
        SentryTag.SERVICE_TASK_NAME.value,
    }
    assert "fingerprint" not in event
    assert "exception" in event
    assert "values" in event["exception"]
    assert event["exception"]["values"][-1]["value"] == "Tracecat API failure"
    assert not {"breadcrumbs", "extra", "request", "user"} & event.keys()
    assert _SENSITIVE_VALUE not in json.dumps(event)


def test_sentry_reporting_failure_does_not_escape(
    sentry_events: list[Event],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del sentry_events
    error = RuntimeError(_SENSITIVE_VALUE)
    monkeypatch.setattr(
        sentry_sdk,
        "capture_exception",
        Mock(side_effect=RuntimeError("synthetic reporting failure")),
    )
    warning = Mock()
    monkeypatch.setattr(sentry_module.logger, "warning", warning)

    capture_api_background_task_failure(
        error,
        task_name="platform_registry_sync",
    )

    warning.assert_called_once_with(
        "Failed to capture API background task failure in Sentry",
        task="platform_registry_sync",
        reporting_error_type="RuntimeError",
    )


@pytest.mark.anyio
async def test_user_failure_is_logged_without_a_sentry_event(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    classification = RuntimeErrorClassification.user(
        kind=RuntimeErrorKind.ACTION_EXECUTION_FAILED,
        message="Action failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    error = application_error_from_classification(classification)
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert sentry_events == []


@pytest.mark.anyio
async def test_user_agent_executor_failure_does_not_emit_sentry(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    error = application_error_from_classification(user_agent_execution_failed())
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert sentry_events == []


@pytest.mark.anyio
async def test_invalid_agent_configuration_does_not_emit_sentry(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    error = application_error_from_classification(invalid_agent_configuration())
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert sentry_events == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            TemporalCancelledError("activity cancelled"),
            id="direct-temporal-cancellation",
        ),
        pytest.param(
            _activity_error_from_cancellation(),
            id="wrapped-temporal-cancellation",
        ),
    ],
)
async def test_temporal_cancellation_is_not_reported_by_attribution_interceptor(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    del workflow_runtime
    capture = Mock()
    monkeypatch.setattr(interceptor_module, "capture_platform_failure", capture)
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(type(error)) as raised:
        await attribution.execute_workflow(_workflow_input())

    assert raised.value is error
    sentry_sdk.flush()
    capture.assert_not_called()
    assert sentry_events == []


@pytest.mark.anyio
async def test_platform_agent_executor_failure_emits_one_sanitized_sentry_event(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    error = application_error_from_classification(
        agent_executor_unclassified(RuntimeError(_SENSITIVE_VALUE))
    )
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert "tags" in event
    tags = event["tags"]
    assert tags[SentryTag.ERROR_KIND.value] == (
        RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED.value
    )
    assert tags[SentryTag.ERROR_OWNER.value] == "platform"
    assert SentryTag.LLM_ROUTE.value not in tags
    assert SentryTag.LLM_PROVIDER_CONFIGURATION.value not in tags
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.anyio
async def test_reporting_failure_does_not_replace_the_workflow_error(
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    classification = RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_RUNTIME_INVARIANT_VIOLATION,
        message="Workflow runtime invariant failed",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
    )
    error = application_error_from_classification(classification)
    monkeypatch.setattr(
        interceptor_module,
        "capture_platform_failure",
        lambda *_: (_ for _ in ()).throw(RuntimeError("capture unavailable")),
    )
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError) as raised:
        await attribution.execute_workflow(_workflow_input())

    assert raised.value is error
    assert sentry_events == []


def test_error_logs_are_not_promoted_to_sentry_events(
    sentry_events: list[Event],
) -> None:
    logger.error("Synthetic log error", value=_SENSITIVE_VALUE)
    sentry_sdk.flush()

    assert sentry_events == []


def test_gateway_captures_once_without_replacing_runtime_capture(
    executor_sentry_events: list[Event], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the real gateway middleware and exception handlers, without DB routes.
    monkeypatch.setattr(gateway_module, "_include_internal_routers", lambda app: None)
    app = gateway_module.create_app()
    app.dependency_overrides[gateway_module.enforce_agent_script_gateway_access] = (
        lambda: None
    )

    async def failing_route(item_id: str) -> None:
        raise RuntimeError(f"{_SENSITIVE_VALUE}:{item_id}")

    app.add_api_route("/internal/items/{item_id}", failing_route)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(
            f"/internal/items/{_SENSITIVE_VALUE}?token={_SENSITIVE_VALUE}"
        )
    sentry_sdk.flush()
    assert response.status_code == 500
    assert len(executor_sentry_events) == 1
    event = executor_sentry_events[0]
    assert "tags" in event
    assert "exception" in event
    assert event["tags"] == {
        SentryTag.ALERT_PRIORITY.value: "urgent",
        SentryTag.SERVICE_NAME.value: "executor",
        SentryTag.COMPONENT.value: "action_gateway",
        SentryTag.ERROR_OWNER.value: "platform",
        SentryTag.API_METHOD.value: "GET",
        SentryTag.API_ROUTE.value: "/internal/items/{item_id}",
    }
    assert _SENSITIVE_VALUE not in json.dumps(event)
    assert any(
        frame.get("function") == "failing_route"
        for value in event["exception"]["values"]
        for frame in value.get("stacktrace", {}).get("frames", [])
    )

    # Ordinary captures still need runtime attribution; gateway ownership must
    # not leak into subsequent Temporal work in the same process.
    sentry_sdk.capture_exception(ValueError(_SENSITIVE_VALUE))
    logger.error(_SENSITIVE_VALUE)
    sentry_sdk.flush()
    assert len(executor_sentry_events) == 1
    error = RuntimeError("synthetic platform failure")
    classification = RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="synthetic platform failure",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )
    capture_platform_failure(
        error,
        classification,
        WorkflowFailureEventContext(
            run_id="00000000-0000-4000-8000-000000000001",
            workflow_type="DSLWorkflow",
            attempt=1,
            trigger_type="manual",
        ),
    )
    sentry_sdk.flush()
    assert len(executor_sentry_events) == 2
    runtime_event = executor_sentry_events[1]
    assert "tags" in runtime_event
    assert SentryTag.COMPONENT.value not in runtime_event["tags"]
    assert runtime_event["tags"][SentryTag.ERROR_OWNER.value] == "platform"


@pytest.mark.parametrize("status_code", [401, 403, 422, 503])
def test_gateway_excludes_handled_errors(
    executor_sentry_events: list[Event],
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
) -> None:
    monkeypatch.setattr(gateway_module, "_include_internal_routers", lambda app: None)
    app = gateway_module.create_app()
    app.dependency_overrides[gateway_module.enforce_agent_script_gateway_access] = (
        lambda: None
    )

    async def expected_error() -> None:
        raise HTTPException(status_code=status_code, detail=_SENSITIVE_VALUE)

    app.add_api_route("/internal/expected", expected_error)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/internal/expected")
    sentry_sdk.flush()
    assert response.status_code == status_code
    assert executor_sentry_events == []


def test_api_capture_preserves_only_active_otel_identifiers(
    api_sentry_events: list[Event],
) -> None:
    span_context = trace.SpanContext(
        trace_id=1,
        span_id=2,
        is_remote=False,
    )
    with trace.use_span(trace.NonRecordingSpan(span_context)):
        capture_api_background_task_failure(
            RuntimeError(_SENSITIVE_VALUE),
            task_name="platform_registry_sync",
        )
    sentry_sdk.flush()
    assert len(api_sentry_events) == 1
    event = api_sentry_events[0]
    assert "contexts" in event
    assert event["contexts"]["tracecat_otel"] == {
        "trace_id": "00000000000000000000000000000001",
        "span_id": "0000000000000002",
    }
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-token"])
def test_gateway_excludes_executor_credential_failures(
    executor_sentry_events: list[Event],
    monkeypatch: pytest.MonkeyPatch,
    authorization: str | None,
) -> None:
    monkeypatch.setattr(gateway_module, "_include_internal_routers", lambda app: None)
    app = gateway_module.create_app()

    async def authenticate(request: Request) -> None:
        # Exercise the real credential verifier; missing/invalid tokens fail
        # before any workspace database lookup is needed.
        await _authenticate_executor(
            request=request,
            workspace_id=None,
            require_workspace="yes",
        )

    async def protected_route() -> None:
        pytest.fail("Unauthorized requests must not reach the route")

    app.add_api_route(
        "/internal/protected", protected_route, dependencies=[Depends(authenticate)]
    )
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/internal/protected", headers=headers)
    sentry_sdk.flush()
    assert response.status_code == 401
    assert response.json() == {"detail": "Unauthorized"}
    assert executor_sentry_events == []


def test_gateway_excludes_request_validation_failure(
    executor_sentry_events: list[Event],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_module, "_include_internal_routers", lambda app: None)
    app = gateway_module.create_app()

    async def validated_route(count: int) -> None:
        pytest.fail("Invalid input must not reach the route")

    app.add_api_route("/internal/validated", validated_route)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/internal/validated", params={"count": "not-an-integer"})
    sentry_sdk.flush()
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "int_parsing"
    assert executor_sentry_events == []


@pytest.mark.parametrize(
    ("error", "status_code", "response_marker"),
    [
        (
            ScopeDeniedError(
                required_scopes=["cases:read"], missing_scopes=["cases:read"]
            ),
            403,
            "insufficient_scope",
        ),
        (EntitlementRequired("synthetic-feature"), 403, "EntitlementRequired"),
        (TracecatQueryTimeoutError(), 422, "query_timeout"),
        (TracecatQueryOverflowError(), 400, "query_numeric_overflow"),
    ],
)
def test_gateway_excludes_typed_dependency_failures(
    executor_sentry_events: list[Event],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
    response_marker: str,
) -> None:
    monkeypatch.setattr(gateway_module, "_include_internal_routers", lambda app: None)
    app = gateway_module.create_app()

    async def failing_dependency() -> None:
        raise error

    async def protected_route() -> None:
        pytest.fail("Failed dependencies must not reach the route")

    app.add_api_route(
        "/internal/protected",
        protected_route,
        dependencies=[Depends(failing_dependency)],
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/internal/protected")
    sentry_sdk.flush()
    assert response.status_code == status_code
    assert response_marker in response.text
    assert executor_sentry_events == []


@pytest.mark.parametrize("component", ["api", "action_gateway"])
@pytest.mark.parametrize(
    "failure_kind",
    ["auth_pool", "main_pool", "operational", "programming", "integrity"],
)
def test_unexpected_database_failures_capture_once_with_safe_request_metadata(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
    failure_kind: str,
) -> None:
    events: list[Event] = request.getfixturevalue(
        "api_sentry_events" if component == "api" else "executor_sentry_events"
    )
    if component == "api":
        app = FastAPI()
        app.add_exception_handler(
            AuthPoolExhaustedError, auth_pool_exhausted_exception_handler
        )
    else:
        monkeypatch.setattr(
            gateway_module, "_include_internal_routers", lambda app: None
        )
        app = gateway_module.create_app()
        app.dependency_overrides[gateway_module.enforce_agent_script_gateway_access] = (
            lambda: None
        )

    pool = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.001,
    )

    async def exhausted_dependency() -> None:
        # These are unexpected exceptions escaping the request; handled domain
        # conflicts remain covered by the quiet HTTP exception tests above.
        error_types = {
            "operational": OperationalError,
            "programming": ProgrammingError,
            "integrity": IntegrityError,
        }
        if error_type := error_types.get(failure_kind):
            raise error_type(
                _SENSITIVE_VALUE,
                {"secret": _SENSITIVE_VALUE},
                RuntimeError(_SENSITIVE_VALUE),
            )
        try:
            connection = pool.connect()
        except SQLAlchemyTimeoutError as error:
            if failure_kind == "main_pool":
                raise
            raise AuthPoolExhaustedError(_SENSITIVE_VALUE) from error
        else:
            connection.close()
            pytest.fail("The held private pool must prevent a second checkout")

    async def protected_route() -> None:
        pytest.fail("An exhausted auth dependency must not reach the route")

    app.add_api_route(
        "/protected", protected_route, dependencies=[Depends(exhausted_dependency)]
    )
    held = pool.connect()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get(
                f"/protected?token={_SENSITIVE_VALUE}",
                headers={"Authorization": f"Bearer {_SENSITIVE_VALUE}"},
            )
        sentry_sdk.flush()
        assert response.status_code == (503 if failure_kind == "auth_pool" else 500)
        if failure_kind == "auth_pool":
            assert response.json()["detail"]["code"] == "auth_database_unavailable"
        [event] = events
        assert "tags" in event
        assert "exception" in event
        assert event["tags"][SentryTag.ERROR_OWNER.value] == "platform"
        assert event["tags"][SentryTag.COMPONENT.value] == component
        assert event["tags"][SentryTag.API_ROUTE.value] == "/protected"
        assert _SENSITIVE_VALUE not in json.dumps(event)
        assert "request" not in event
        expected_type = {
            "auth_pool": "AuthPoolExhaustedError",
            "main_pool": "TimeoutError",
            "operational": "OperationalError",
            "programming": "ProgrammingError",
            "integrity": "IntegrityError",
        }[failure_kind]
        assert event["exception"]["values"][-1]["type"] == expected_type
    finally:
        held.close()
        recovered = pool.connect()
        recovered.close()
        pool.dispose()


@pytest.mark.parametrize("component", ["api", "action_gateway"])
@pytest.mark.parametrize(
    ("rpc_status", "expected_status", "expected_priority"),
    [
        (RPCStatusCode.DEADLINE_EXCEEDED, 503, AlertPriority.LOW),
        (RPCStatusCode.UNAVAILABLE, 503, AlertPriority.URGENT),
        (RPCStatusCode.RESOURCE_EXHAUSTED, 503, AlertPriority.URGENT),
        (RPCStatusCode.INTERNAL, 500, AlertPriority.URGENT),
    ],
)
def test_temporal_rpc_errors_page_unless_deadline_exceeded(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
    rpc_status: RPCStatusCode,
    expected_status: int,
    expected_priority: AlertPriority,
) -> None:
    events: list[Event] = request.getfixturevalue(
        "api_sentry_events" if component == "api" else "executor_sentry_events"
    )
    if component == "api":
        app = FastAPI()
        app.add_exception_handler(Exception, generic_exception_handler)
        app.add_exception_handler(RPCError, temporal_rpc_exception_handler)
    else:
        monkeypatch.setattr(
            gateway_module, "_include_internal_routers", lambda app: None
        )
        app = gateway_module.create_app()
        app.dependency_overrides[gateway_module.enforce_agent_script_gateway_access] = (
            lambda: None
        )

    async def list_executions() -> None:
        raise RPCError(_SENSITIVE_VALUE, rpc_status, b"")

    app.add_api_route("/executions", list_executions)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/executions")
    sentry_sdk.flush()

    assert response.status_code == expected_status
    [event] = events
    assert "tags" in event
    assert event["tags"][SentryTag.ALERT_PRIORITY.value] == expected_priority
    assert event["tags"][SentryTag.COMPONENT.value] == component
    assert "tracecat.api_capture" not in event["tags"]
    assert event.get("level") == (
        "warning" if expected_priority is AlertPriority.LOW else "error"
    )
    is_triage = event.get("fingerprint") == ["tracecat-api-triage-v1", "{{ default }}"]
    assert is_triage is (expected_priority is AlertPriority.LOW)
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize("component", ["api", "action_gateway"])
def test_lost_database_connection_is_low_priority(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
) -> None:
    events: list[Event] = request.getfixturevalue(
        "api_sentry_events" if component == "api" else "executor_sentry_events"
    )
    if component == "api":
        app = FastAPI()
        app.add_exception_handler(Exception, generic_exception_handler)
        app.add_exception_handler(DBAPIError, database_exception_handler)
    else:
        monkeypatch.setattr(
            gateway_module, "_include_internal_routers", lambda app: None
        )
        app = gateway_module.create_app()
        app.dependency_overrides[gateway_module.enforce_agent_script_gateway_access] = (
            lambda: None
        )

    async def get_case() -> None:
        raise DBAPIError(
            _SENSITIVE_VALUE, {}, ConnectionDoesNotExistError(_SENSITIVE_VALUE)
        )

    app.add_api_route("/cases", get_case)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/cases")
    sentry_sdk.flush()

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "db_connection_lost"
    [event] = events
    assert "tags" in event
    assert event["tags"][SentryTag.ALERT_PRIORITY.value] == AlertPriority.LOW
    assert event.get("level") == "warning"
    assert event.get("fingerprint") == ["tracecat-api-triage-v1", "{{ default }}"]
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.parametrize("component", ["api", "action_gateway"])
def test_request_trace_survives_span_unwind(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
) -> None:
    previous_propagator = get_global_textmap()
    # Register cleanup before initialization so setup failures restore it too.
    request.addfinalizer(lambda: set_global_textmap(previous_propagator))
    shutdown_platform_tracing()
    monkeypatch.setattr(sentry_module.config, "TRACECAT__PLATFORM_OTEL_ENABLED", True)
    service = "tracecat-api" if component == "api" else "tracecat-executor"
    monkeypatch.setattr(sentry_module.config, "TRACECAT__SERVICE_NAME", service)
    exporter = InMemorySpanExporter()
    initialize_platform_tracing(service, exporter=exporter)
    transport = _InMemoryTransport()
    initializer = (
        initialize_api_sentry if component == "api" else initialize_executor_sentry
    )
    initializer(
        dsn="https://public@example.com/1",
        environment="test-eu",
        release="tracecat@test",
        transport=transport,
    )
    try:
        if component == "api":
            app = FastAPI()
            instrument_fastapi_app(app, service_name=service)
        else:
            monkeypatch.setattr(
                gateway_module, "_include_internal_routers", lambda app: None
            )
            app = gateway_module.create_app()

        async def failing_route(item_id: str) -> None:
            raise RuntimeError(f"{_SENSITIVE_VALUE}:{item_id}")

        app.add_api_route("/items/{item_id}", failing_route)
        with TestClient(app, raise_server_exceptions=False) as client:
            for _ in range(2):
                response = client.get(
                    f"/items/{_SENSITIVE_VALUE}?token={_SENSITIVE_VALUE}"
                )
                assert response.status_code == 500
        sentry_sdk.flush()
        assert not trace.get_current_span().get_span_context().is_valid
        assert len(transport.events) == 2
        spans = exporter.get_finished_spans()
        assert len(spans) == 2
        captured_ids: list[str] = []
        for event, span in zip(transport.events, spans, strict=True):
            assert "contexts" in event
            span_context = span.get_span_context()
            assert span_context is not None
            assert event["contexts"]["tracecat_otel"] == {
                "trace_id": f"{span_context.trace_id:032x}",
                "span_id": f"{span_context.span_id:016x}",
            }
            captured_id = event["contexts"]["tracecat_otel"]["trace_id"]
            assert isinstance(captured_id, str)
            captured_ids.append(captured_id)
            assert _SENSITIVE_VALUE not in json.dumps(event)
        assert captured_ids[0] != captured_ids[1]
    finally:
        shutdown_platform_tracing()
        sentry_sdk.init(
            dsn=None, default_integrations=False, auto_enabling_integrations=False
        )


def test_disabled_sentry_leaves_trace_context_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with sentry_sdk.isolation_scope() as scope:
        # A configured SDK with no DSN must also skip scope writes.
        scope.set_client(
            Client(
                dsn=None, default_integrations=False, auto_enabling_integrations=False
            )
        )
        set_context = Mock()
        monkeypatch.setattr(sentry_sdk, "set_context", set_context)
        span = trace.NonRecordingSpan(
            trace.SpanContext(trace_id=1, span_id=2, is_remote=False)
        )
        _sanitize_server_span(span, {"type": "http"})
        set_context.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("timeout_type", list(TimeoutType))
@pytest.mark.parametrize("wrapped", [False, True])
async def test_terminal_activity_timeout_reaches_sentry(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    timeout_type: TimeoutType,
    wrapped: bool,
) -> None:
    del workflow_runtime
    timeout = TemporalTimeoutError(
        _SENSITIVE_VALUE,
        type=timeout_type,
        last_heartbeat_details=[_SENSITIVE_VALUE],
    )
    activity_error = ActivityError(
        _SENSITIVE_VALUE,
        scheduled_event_id=1,
        started_event_id=2,
        identity=_SENSITIVE_VALUE,
        activity_type="execute_action_activity",
        activity_id=_SENSITIVE_VALUE,
        retry_state=None,
    )
    activity_error.__cause__ = timeout
    error: Exception = activity_error
    if wrapped:
        error = ApplicationError("synthetic action failure", non_retryable=True)
        error.__cause__ = activity_error
    interceptor = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))
    with pytest.raises(ApplicationError):
        await interceptor.execute_workflow(_workflow_input())
    sentry_sdk.flush()
    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert "tags" in event
    assert event["tags"][SentryTag.ERROR_OWNER.value] == "platform"
    assert (
        event["tags"][SentryTag.ACTIVITY_TIMEOUT_TYPE.value]
        == timeout_type.name.lower()
    )
    assert _SENSITIVE_VALUE not in json.dumps(event)


def test_workflow_timeout_is_not_labeled_as_activity_timeout(
    sentry_events: list[Event],
) -> None:
    error = TemporalTimeoutError(
        "synthetic timeout", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[]
    )
    classification = RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.RUNTIME_UNCLASSIFIED,
        message="synthetic failure",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )
    capture_platform_failure(
        error,
        classification,
        WorkflowFailureEventContext(
            run_id="00000000-0000-4000-8000-000000000001",
            workflow_type="DSLWorkflow",
            attempt=1,
            trigger_type="manual",
        ),
    )
    sentry_sdk.flush()
    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert "tags" in event
    assert SentryTag.ACTIVITY_TIMEOUT_TYPE.value not in event["tags"]


@pytest.mark.anyio
async def test_activity_capture_preserves_source_stack_across_temporal_transport(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
) -> None:
    del workflow_runtime
    environment = ActivityEnvironment()
    environment.info = replace(
        environment.info, activity_type="execute_action", attempt=5
    )
    classification = agent_executor_unclassified(RuntimeError())

    async def source_failure() -> None:
        with activity_error_boundary(lambda _: classification):
            raise RuntimeError(_SENSITIVE_VALUE)

    with pytest.raises(ApplicationError) as raised:
        await environment.run(source_failure)
    capture = extract_error_capture(raised.value, classification)
    assert capture is not None
    payloads = await DataConverter.default.encode(raised.value.details)
    details = await DataConverter.default.decode(payloads)
    transported = application_error_from_classification(classification, *details)
    assert extract_error_capture(transported, classification) == capture
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(
        _RaisingInbound(transported)
    )
    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    assert len(sentry_events) == 2
    terminal_event = sentry_events[1]
    assert "contexts" in terminal_event
    assert (
        terminal_event["contexts"]["tracecat_workflow"]["source_event_id"]
        == capture.event_id
    )
    event = sentry_events[0]
    assert "tags" in event
    assert "exception" in event
    assert event["tags"]["tracecat.capture.boundary"] == "activity"
    assert event["tags"][SentryTag.ACTIVITY_ATTEMPT.value] == "5"
    assert event["tags"][SentryTag.RETRY_SUSTAINED.value] == "true"
    assert _SENSITIVE_VALUE not in json.dumps(event)
    assert any(
        frame["function"] == "source_failure"
        for exception in event["exception"]["values"]
        for frame in exception.get("stacktrace", {}).get("frames", [])
    )


@pytest.mark.anyio
@pytest.mark.parametrize("failure_mode", ["disabled", "dropped", "raises"])
async def test_activity_capture_failure_keeps_terminal_fallback(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    del workflow_runtime
    classification = agent_executor_unclassified(RuntimeError())
    environment = ActivityEnvironment()
    with monkeypatch.context() as patch:
        if failure_mode == "disabled":
            patch.setattr(sentry_sdk.get_client(), "is_active", lambda: False)
        elif failure_mode == "dropped":
            patch.setattr(sentry_sdk, "capture_exception", lambda _: None)
        else:
            patch.setattr(
                sentry_sdk, "capture_exception", Mock(side_effect=RuntimeError())
            )
        capture = environment.run(
            capture_activity_failure, RuntimeError(), classification
        )
    assert capture is None
    error = application_error_from_classification(classification, capture=capture)
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))
    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    assert len(sentry_events) == 1


def test_activity_user_failure_is_quiet(sentry_events: list[Event]) -> None:
    capture = ActivityEnvironment().run(
        lambda: capture_activity_failure(
            RuntimeError(_SENSITIVE_VALUE),
            user_agent_execution_failed(),
            diagnostics=(
                LLMErrorDiagnostics(route="managed", provider_configuration="builtin"),
            ),
        )
    )
    assert capture is None
    assert sentry_events == []


def test_activity_attempts_share_group_but_different_roots_do_not(
    sentry_events: list[Event],
) -> None:
    environment = ActivityEnvironment()
    classification = agent_executor_unclassified()
    for attempt in (1, 5):
        environment.info = replace(environment.info, attempt=attempt)
        environment.run(capture_activity_failure, RuntimeError(), classification)
    environment.run(capture_activity_failure, OSError(), classification)
    fingerprints = [event.get("fingerprint") for event in sentry_events]
    assert len(fingerprints) == 3
    assert fingerprints[0] == fingerprints[1]
    assert fingerprints[0] != fingerprints[2]


def test_activity_capture_emits_only_at_milestone_attempts_with_sustained_tag(
    sentry_events: list[Event],
) -> None:
    environment = ActivityEnvironment()
    classification = agent_executor_unclassified()
    captures: dict[int, object] = {}

    for attempt in (1, 2, 5, 6, 20, 21):
        environment.info = replace(
            environment.info, activity_type="prepare_agent_run", attempt=attempt
        )
        captures[attempt] = environment.run(
            capture_activity_failure, RuntimeError(_SENSITIVE_VALUE), classification
        )
    sentry_sdk.flush()

    assert captures[1] is not None
    assert captures[2] is None
    assert captures[5] is not None
    assert captures[6] is None
    assert captures[20] is not None
    assert captures[21] is None
    assert len(sentry_events) == 3
    assert [
        (
            event["tags"][SentryTag.ACTIVITY_ATTEMPT.value],
            event["tags"][SentryTag.RETRY_SUSTAINED.value],
        )
        for event in sentry_events
        if "tags" in event
    ] == [
        ("1", "false"),
        ("5", "true"),
        ("20", "true"),
    ]
    assert all(_SENSITIVE_VALUE not in json.dumps(event) for event in sentry_events)


@pytest.mark.anyio
@pytest.mark.parametrize("attempt", [1, 2, 6, 25])
async def test_terminal_platform_capture_fires_regardless_of_attempt(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    attempt: int,
) -> None:
    del workflow_runtime
    environment = ActivityEnvironment()
    environment.info = replace(
        environment.info, activity_type="prepare_agent_run", attempt=attempt
    )
    classification = agent_executor_unclassified(RuntimeError())

    async def failing_activity() -> None:
        with activity_error_boundary(lambda _: classification):
            raise RuntimeError(_SENSITIVE_VALUE)

    with pytest.raises(ApplicationError) as raised:
        await environment.run(failing_activity)

    activity_event_count = 1 if attempt == 1 else 0
    assert len(sentry_events) == activity_event_count
    capture = extract_error_capture(raised.value, classification)
    assert (capture is not None) is (attempt == 1)

    attribution = _RuntimeErrorAttributionWorkflowInterceptor(
        _RaisingInbound(raised.value)
    )
    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    sentry_sdk.flush()

    assert len(sentry_events) == activity_event_count + 1
    terminal_event = sentry_events[-1]
    assert terminal_event.get("fingerprint") == [
        "tracecat-runtime-v1",
        classification.kind.value,
        "{{ default }}",
    ]
    assert "tags" in terminal_event
    assert terminal_event["tags"] == {
        SentryTag.ALERT_PRIORITY.value: "urgent",
        SentryTag.SERVICE_NAME.value: "worker",
        SentryTag.WORKFLOW_ATTEMPT.value: "1",
        SentryTag.WORKFLOW_TYPE.value: "DSLWorkflow",
        SentryTag.ERROR_CAUSE_TYPE.value: "RuntimeError",
        SentryTag.ERROR_KIND.value: classification.kind.value,
        SentryTag.ERROR_OWNER.value: "platform",
        SentryTag.ERROR_RETRY_DISPOSITION.value: classification.retry_disposition.value,
        SentryTag.TRIGGER_TYPE.value: "manual",
    }
    assert "contexts" in terminal_event
    expected_workflow_context: dict[str, object] = {
        "attempt": 1,
        "run_id": "00000000-0000-4000-8000-000000000001",
        "trigger_type": "manual",
        "type": "DSLWorkflow",
    }
    if capture is not None:
        expected_workflow_context["source_event_id"] = capture.event_id
    assert terminal_event["contexts"]["tracecat_workflow"] == expected_workflow_context
    assert _SENSITIVE_VALUE not in json.dumps(terminal_event)

    capture_platform_failure(
        RuntimeError(_SENSITIVE_VALUE),
        classification,
        WorkflowFailureEventContext(
            run_id="00000000-0000-4000-8000-000000000001",
            workflow_type="DSLWorkflow",
            attempt=attempt,
            trigger_type="manual",
        ),
    )
    sentry_sdk.flush()
    assert len(sentry_events) == activity_event_count + 2
    direct_terminal_event = sentry_events[-1]
    assert "tags" in direct_terminal_event
    assert direct_terminal_event["tags"][SentryTag.WORKFLOW_ATTEMPT.value] == str(
        attempt
    )
    assert _SENSITIVE_VALUE not in json.dumps(direct_terminal_event)


def test_activity_receipt_deduplicates_only_matching_source(
    sentry_events: list[Event],
) -> None:
    environment = ActivityEnvironment()
    classification = agent_executor_unclassified()
    receipt = environment.run(capture_activity_failure, RuntimeError(), classification)
    assert receipt is not None
    repeated = environment.run(
        lambda: capture_activity_failure(
            RuntimeError(), classification, existing_capture=receipt
        )
    )
    assert repeated == receipt
    assert len(sentry_events) == 1
    different = classification.model_copy(update={"cause_type": "OSError"})
    environment.run(
        lambda: capture_activity_failure(OSError(), different, existing_capture=receipt)
    )
    assert len(sentry_events) == 2
    assert (
        receipt.for_aggregate(classification, [(classification, receipt)]) is not None
    )
    assert (
        receipt.for_aggregate(
            classification, [(classification, receipt), (classification, None)]
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("provider_configuration", ["builtin", "custom", None])
async def test_llm_dimensions_survive_activity_and_workflow_sentry_sanitization(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    provider_configuration: Literal["builtin", "custom"] | None,
) -> None:
    del workflow_runtime
    classification = agent_executor_unclassified()
    diagnostic = LLMErrorDiagnostics(
        route="managed", provider_configuration=provider_configuration
    )
    error = application_error_from_classification(
        classification,
        build_error_transport_detail(classification, diagnostic),
    )
    error.__cause__ = RuntimeError(_SENSITIVE_VALUE)
    with pytest.raises(ApplicationError) as wrapped:
        ActivityEnvironment().run(
            lambda: raise_wrapped_application_error(
                error, fallback_classification=classification
            )
        )
    error = wrapped.value
    assert extract_error_capture(error, classification) is not None
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))
    with pytest.raises(ApplicationError):
        await attribution.execute_workflow(_workflow_input())
    assert len(sentry_events) == 2
    for event in sentry_events:
        assert "tags" in event
        assert event["tags"][SentryTag.LLM_ROUTE.value] == "managed"
        assert event["tags"][SentryTag.LLM_PROVIDER_CONFIGURATION.value] == (
            provider_configuration or "unknown"
        )
        assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "diagnostic",
    [
        None,
        {"unrelated": _SENSITIVE_VALUE},
        {"route": "managed", "url": _SENSITIVE_VALUE},
        {"route": "managed", "provider_configuration": _SENSITIVE_VALUE},
    ],
)
async def test_invalid_domain_diagnostics_do_not_change_terminal_reporting(
    sentry_events: list[Event],
    workflow_runtime: _WorkflowInfo,
    diagnostic: object,
) -> None:
    del workflow_runtime
    classification = agent_executor_unclassified()
    error = application_error_from_classification(
        classification, build_error_transport_detail(classification, diagnostic)
    )
    attribution = _RuntimeErrorAttributionWorkflowInterceptor(_RaisingInbound(error))

    with pytest.raises(ApplicationError) as raised:
        await attribution.execute_workflow(_workflow_input())

    assert raised.value is error
    assert len(sentry_events) == 1
    event = sentry_events[0]
    assert "tags" in event
    assert SentryTag.LLM_ROUTE.value not in event["tags"]
    assert SentryTag.LLM_PROVIDER_CONFIGURATION.value not in event["tags"]
    assert _SENSITIVE_VALUE not in json.dumps(event)


@pytest.mark.anyio
@pytest.mark.parametrize("transport_failure", [False, True])
async def test_proxy_source_capture_keeps_safe_origin_and_receipt(
    sentry_events: list[Event], tmp_path: Path, transport_failure: bool
) -> None:
    errors: list[LLMProxyError] = []

    async def upstream(request: httpx.Request) -> httpx.Response:
        if transport_failure:
            raise httpx.ConnectError(_SENSITIVE_VALUE, request=request)
        return httpx.Response(401, text=_SENSITIVE_VALUE)

    proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=LLMRoutingPlan(
            managed_route=LLMRoute(
                base_url="https://example.com", model_provider="openai", mode="managed"
            ),
            direct_routes={},
        ),
        on_error=errors.append,
    )
    writer = Mock()
    writer.is_closing.return_value = False
    writer.drain = AsyncMock()
    environment = ActivityEnvironment()
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        proxy._client = client
        for _ in range(2):
            await environment.run(
                proxy._forward_request,
                {
                    "method": "POST",
                    "path": "/v1/messages",
                    "route_path": "/v1/messages",
                    "headers": {"Authorization": _SENSITIVE_VALUE},
                    "body": b"{}",
                },
                writer,
            )
    assert len(errors) == len(sentry_events) == 1
    error = errors[0]
    assert error.sentry_capture is not None
    event = sentry_events[0]
    assert "event_id" in event
    assert error.sentry_capture.event_id == event["event_id"]
    assert error.classification.owner is RuntimeErrorOwner.PLATFORM
    expected_type = "ConnectError" if transport_failure else "HTTPStatusError"
    assert error.classification.cause_type == expected_type
    assert "contexts" in event
    assert "exception" in event
    assert event["contexts"]["tracecat_proxy"]["route"] == "managed"
    assert "tags" in event
    assert event["tags"][SentryTag.LLM_ROUTE.value] == "managed"
    if not transport_failure:
        assert event["contexts"]["tracecat_proxy"]["status_code"] == 401
    frames = [
        frame
        for value in event["exception"]["values"]
        for frame in value.get("stacktrace", {}).get("frames", [])
    ]
    assert any(
        frame["function"]
        == ("upstream" if transport_failure else "_forward_http_backend_request")
        for frame in frames
    )
    assert all("vars" not in frame for frame in frames)
    assert _SENSITIVE_VALUE not in json.dumps(event)
    assert "https://example.com" not in json.dumps(event)


@pytest.mark.anyio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("stopping", [False, True])
async def test_proxy_body_failure_preserves_source_diagnostics_unless_stopping(
    sentry_events: list[Event], tmp_path: Path, streaming: bool, stopping: bool
) -> None:
    errors: list[LLMProxyError] = []
    diagnostic = LLMErrorDiagnostics(route="managed", provider_configuration="custom")
    proxy = LLMSocketProxy(
        socket_path=tmp_path / "llm.sock",
        routing_plan=LLMRoutingPlan(
            managed_route=LLMRoute(
                base_url="https://example.com", model_provider="openai", mode="managed"
            ),
            direct_routes={},
        ),
        on_error=errors.append,
    )
    proxy._stopping = stopping
    writer = Mock()
    writer.is_closing.return_value = False
    writer.drain = AsyncMock()

    async def body() -> AsyncIterator[bytes]:
        yield b"partial response"
        raise httpx.ReadTimeout(_SENSITIVE_VALUE)

    for _ in range(2):
        await ActivityEnvironment().run(
            proxy._write_response,
            writer,
            status_code=200,
            reason_phrase="OK",
            headers={
                "content-type": "text/event-stream" if streaming else "application/json"
            },
            body_chunks=body(),
            method="POST",
            route_path="/v1/messages",
            diagnostic_factory=lambda: diagnostic,
        )

    if stopping:
        assert errors == sentry_events == []
        return
    assert len(errors) == len(sentry_events) == 1
    error = errors[0]
    event = sentry_events[0]
    assert "event_id" in event
    assert "tags" in event
    assert "exception" in event
    assert error.diagnostic == diagnostic
    assert error.sentry_capture is not None
    assert error.sentry_capture.event_id == event["event_id"]
    assert error.classification.kind is RuntimeErrorKind.AGENT_LLM_READ_TIMEOUT
    assert event["tags"][SentryTag.LLM_PROVIDER_CONFIGURATION.value] == "custom"
    assert any(
        frame["function"] == "body"
        for value in event["exception"]["values"]
        for frame in value.get("stacktrace", {}).get("frames", [])
    )
    assert _SENSITIVE_VALUE not in json.dumps(event)
