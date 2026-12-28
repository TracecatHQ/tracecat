"""Backend registration and service delegation without a private implementation."""

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import UUID, uuid4

import pytest
from claude_agent_sdk.types import UserMessage
from pydantic import TypeAdapter, ValidationError
from temporalio import workflow
from temporalio.api.workflowservice.v1 import StartWorkflowExecutionResponse
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowUpdateFailedError,
    WorkflowUpdateRPCTimeoutOrCancelledError,
)
from temporalio.converter import PayloadCodec
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import ConnectConfig, RPCError, RPCStatusCode, ServiceClient
from tracecat_ee.agent.workflows.durable import DurableAgentWorkflow

from tracecat.agent.backends import registry
from tracecat.agent.backends.base import AgentBackend, workflow_context
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.backends.schemas import (
    AgentWorkflowArgs,
    WorkflowApprovalSubmission,
    WorkflowCancelRequest,
)
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    SessionDeleteContext,
    SessionDispatchUncertain,
    SessionForkContext,
    SessionTurnActiveError,
    SessionTurnContext,
    SessionWorkflowContext,
    TurnResult,
    WithdrawResult,
)
from tracecat.agent.constants import AGENT_TIMEOUT_SECONDS_DEFAULT
from tracecat.agent.control.schemas import (
    AgentCancelControl,
    AgentControlReceipt,
    AgentControlRequest,
    AgentControlStatus,
    AgentSteerControl,
    AgentWithdrawControl,
)
from tracecat.agent.mcp.stdio_probe_types import StdioMCPProbeResult
from tracecat.agent.mcp.stdio_runner import StdioMCPServer
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.references.prompts import ARTIFACT_MENTION_PROMPT
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.activities import (
    CreateSessionInput,
    create_session_activity,
)
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.results import RunStarted
from tracecat.agent.session.schemas import AgentSessionCreate, AgentSessionUpdate
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity, TurnLifecycle
from tracecat.agent.stream.feed import SessionFeedEventType
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.chat.schemas import BasicChatRequest, ChatPageContext
from tracecat.db.models import AgentSession, AgentSessionHistory
from tracecat.dsl._converter import get_data_converter
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatServiceError,
    TracecatValidationError,
)
from tracecat.temporal.codec import TemporalPayloadCodecError
from tracecat.tiers.enums import Entitlement


@pytest.fixture(autouse=True)
def clean_backend_registry() -> Iterator[None]:
    registry.get_agent_backends.cache_clear()
    yield
    registry.get_agent_backends.cache_clear()


@pytest.fixture(autouse=True)
def entitled_to_non_default_backends() -> Iterator[None]:
    # The entitlement gate has its own tests in test_agent_backend_entitlement.
    with patch(
        "tracecat.agent.backends.access.is_org_entitled",
        AsyncMock(return_value=True),
    ):
        yield


class FeedEvents(list[tuple[SessionFeedEventType, UUID, UUID | None]]):
    """Published events, plus the (workspace_id, session_id) feed each went to."""

    def __init__(self) -> None:
        super().__init__()
        self.destinations: list[tuple[UUID, UUID]] = []


@pytest.fixture(autouse=True)
def feed_events(monkeypatch: pytest.MonkeyPatch) -> FeedEvents:
    """Record session feed publishes instead of writing to Redis."""
    events = FeedEvents()

    async def publish(**kwargs: object) -> None:
        event_type = kwargs["type"]
        run_id = kwargs["run_id"]
        stream_id = kwargs.get("stream_id")
        assert isinstance(event_type, SessionFeedEventType)
        assert isinstance(run_id, UUID)
        assert stream_id is None or isinstance(stream_id, UUID)
        workspace_id, session_id = kwargs["workspace_id"], kwargs["session_id"]
        assert isinstance(workspace_id, UUID) and isinstance(session_id, UUID)
        events.append((event_type, run_id, stream_id))
        events.destinations.append((workspace_id, session_id))

    monkeypatch.setattr("tracecat.agent.backends.base.publish_session_event", publish)
    monkeypatch.setattr("tracecat.agent.session.service.publish_session_event", publish)
    return events


def entry(name: str, factory: object) -> SimpleNamespace:
    return SimpleNamespace(name=name, load=Mock(return_value=factory))


def test_discovery_loads_factories_once_and_rejects_unknown_backends():
    provider = DefaultBackend()
    factory = Mock(return_value=provider)
    with patch.object(
        registry, "entry_points", return_value=[entry("external", factory)]
    ):
        assert registry.get_agent_backend("external") is provider
        assert registry.get_agent_backend("external") is provider
        assert isinstance(registry.get_agent_backend(None), DefaultBackend)
        factory.assert_called_once_with()
        with pytest.raises(TracecatValidationError, match="unavailable"):
            registry.get_agent_backend("missing")


@pytest.mark.parametrize(
    "entries, error",
    [
        ([entry("oss", DefaultBackend)], ValueError),
        (
            [
                entry("external", DefaultBackend),
                entry("external", DefaultBackend),
            ],
            ValueError,
        ),
        ([entry("invalid.name", DefaultBackend)], ValueError),
        ([entry("x" * 51, DefaultBackend)], ValueError),
        ([entry("external", object())], TypeError),
        ([entry("external", lambda: object())], TypeError),
    ],
)
def test_invalid_plugins_fail_closed(entries, error):
    with (
        patch.object(registry, "entry_points", return_value=entries),
        pytest.raises(error),
    ):
        registry.get_agent_backends()


def test_disabled_plugins_cannot_be_selected():
    provider = DefaultBackend()
    with (
        patch.object(provider, "is_enabled", return_value=False),
        patch.object(
            registry, "entry_points", return_value=[entry("external", lambda: provider)]
        ),
        pytest.raises(TracecatValidationError, match="unavailable"),
    ):
        registry.get_agent_backend("external")


def test_subagent_approvals_need_an_enabled_backend_that_runs_them():
    class ApprovingBackend(DefaultBackend):
        subagent_approvals = True

    # The built-in backend never runs approval-gated subagents.
    assert DefaultBackend.subagent_approvals is False
    with patch.object(registry, "entry_points", return_value=[]):
        assert not registry.subagent_approvals_available()
    registry.get_agent_backends.cache_clear()
    provider = ApprovingBackend()
    with patch.object(
        registry, "entry_points", return_value=[entry("external", lambda: provider)]
    ):
        assert registry.subagent_approvals_available()
        with patch.object(provider, "is_enabled", return_value=False):
            assert not registry.subagent_approvals_available()


@pytest.mark.parametrize(
    "missing",
    ["name", "task_queue", "default_harness", "supported_harnesses", "workflow"],
)
def test_discovery_rejects_missing_required_attributes(missing: str):
    class IncompleteBackend(AgentBackend[None, None]):
        async def prepare_fork(self, context: SessionForkContext) -> None:
            pass

        async def register_stdio_mcp_server(
            self, server: StdioMCPServer, env: dict[str, str] | None
        ) -> StdioMCPProbeResult:
            raise NotImplementedError

        async def build_workflow_args(self, context: SessionWorkflowContext) -> None:
            return None

    attributes: dict[str, object] = {
        "name": "Example backend",
        "task_queue": "example-queue",
        "default_harness": "custom",
        "supported_harnesses": frozenset({"custom"}),
        "workflow": DurableAgentWorkflow,
    }
    for field, value in attributes.items():
        if field != missing:
            setattr(IncompleteBackend, field, value)
    with (
        patch.object(
            registry,
            "entry_points",
            return_value=[entry("external", IncompleteBackend)],
        ),
        pytest.raises((TypeError, ValueError), match=f"external: {missing}"),
    ):
        registry.get_agent_backends()


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", ""),
        ("name", "  "),
        ("name", 123),
        ("task_queue", ""),
        ("task_queue", "  "),
        ("task_queue", 123),
        ("default_harness", None),
        ("default_harness", 123),
        ("supported_harnesses", "claude_code"),
        ("supported_harnesses", ["claude_code"]),
        ("supported_harnesses", frozenset({"claude_code", 123})),
        ("subagent_approvals", "yes"),
        ("subagent_approvals", 1),
        ("steering", "yes"),
        ("steering", 1),
        ("withdrawing", "yes"),
        ("withdrawing", 1),
        ("caller_owned_turns", "yes"),
        ("caller_owned_turns", 1),
        ("workflow", None),
        ("workflow", object()),
    ],
)
def test_discovery_rejects_malformed_required_attributes(field: str, value: object):
    class MalformedBackend(DefaultBackend):
        pass

    setattr(MalformedBackend, field, value)
    with (
        patch.object(
            registry, "entry_points", return_value=[entry("external", MalformedBackend)]
        ),
        pytest.raises((TypeError, ValueError), match=f"external: {field}"),
    ):
        registry.get_agent_backends()


def test_caller_owned_turns_require_a_turn_result_parser():
    class NoParserBackend(DefaultBackend):
        pass

    # Reset to the base method, as an installed backend that sets only the flag.
    NoParserBackend.parse_turn_result = AgentBackend.parse_turn_result
    with (
        patch.object(
            registry, "entry_points", return_value=[entry("external", NoParserBackend)]
        ),
        pytest.raises(TypeError, match="external: caller_owned_turns requires"),
    ):
        registry.get_agent_backends()


def test_backends_do_not_parse_turn_results_unless_they_opt_in():
    class OptedOutBackend(DefaultBackend):
        caller_owned_turns = False

    OptedOutBackend.parse_turn_result = AgentBackend.parse_turn_result
    with patch.object(
        registry, "entry_points", return_value=[entry("external", OptedOutBackend)]
    ):
        provider = registry.get_agent_backends()["external"]
    assert provider.caller_owned_turns is False
    with pytest.raises(NotImplementedError):
        provider.parse_turn_result({})


def test_builtin_backend_reads_the_output_of_a_decoded_turn_result():
    session_id = uuid4()
    decoded = {
        "output": {"verdict": "benign"},
        "duration": 1.5,
        "session_id": str(session_id),
    }
    provider = DefaultBackend()
    assert provider.caller_owned_turns is True
    assert provider.parse_turn_result(decoded) == TurnResult(
        output={"verdict": "benign"}
    )
    with pytest.raises(ValidationError):
        provider.parse_turn_result({"output": "missing duration and session"})


def test_builtin_backend_reports_a_cancelled_turn_as_an_error():
    # A cancelled built-in turn returns normally with output=None.
    decoded = {"output": None, "duration": 0.2, "session_id": str(uuid4())}
    result = DefaultBackend().parse_turn_result(decoded)
    assert result.output is None
    assert result.error == "Agent turn ended without output"


@pytest.mark.parametrize("method", ["run", "set_approvals", "request_cancel"])
@pytest.mark.parametrize("missing", [False, True])
def test_discovery_rejects_missing_or_noncallable_workflow_methods(
    method: str, missing: bool
):
    methods: dict[str, object] = {
        "run": AsyncMock(),
        "set_approvals": Mock(),
        "request_cancel": Mock(),
    }
    if missing:
        del methods[method]
    else:
        methods[method] = None
    provider = DefaultBackend()
    with (
        patch.object(provider, "workflow", type("IncompleteWorkflow", (), methods)),
        patch.object(
            registry, "entry_points", return_value=[entry("external", lambda: provider)]
        ),
        pytest.raises(TypeError, match=f"external: workflow.{method}"),
    ):
        registry.get_agent_backends()


class UndecoratedWorkflow:
    async def run(self, args: str) -> str:
        return args

    def set_approvals(self, submission: WorkflowApprovalSubmission) -> bool:
        return True

    def request_cancel(self, request: WorkflowCancelRequest) -> None:
        pass


@workflow.defn
class RegisteredWorkflow:
    @workflow.run
    async def run(self, args: str) -> str:
        return args

    @workflow.update(name="approve")
    def set_approvals(self, submission: WorkflowApprovalSubmission) -> bool:
        return True

    @workflow.update(name="cancel")
    def request_cancel(self, request: WorkflowCancelRequest) -> None:
        pass


@pytest.mark.parametrize(
    "missing", ["all", "defn", "run", "set_approvals", "request_cancel"]
)
def test_discovery_rejects_missing_temporal_definitions(missing: str):
    provider = DefaultBackend()
    with pytest.MonkeyPatch.context() as patcher:
        if missing == "all":
            candidate = UndecoratedWorkflow
        elif missing == "defn":
            # Inherited metadata does not register a subclass with Temporal.
            candidate = type("UnregisteredWorkflow", (RegisteredWorkflow,), {})
        else:
            candidate = RegisteredWorkflow
            # A callable replacement must not pass using stale class metadata.
            patcher.setattr(candidate, missing, getattr(UndecoratedWorkflow, missing))
        patcher.setattr(provider, "workflow", candidate)
        patcher.setattr(
            registry, "entry_points", lambda **_: [entry("external", lambda: provider)]
        )
        field = "workflow" if missing in {"all", "defn"} else f"workflow.{missing}"
        with pytest.raises(TypeError, match=f"external: {field}"):
            registry.get_agent_backends()


def test_discovery_accepts_registered_updates_with_custom_names():
    provider = DefaultBackend()
    with (
        patch.object(provider, "workflow", RegisteredWorkflow),
        patch.object(
            registry, "entry_points", return_value=[entry("external", lambda: provider)]
        ),
    ):
        assert registry.get_agent_backend("external") is provider


def test_discovery_accepts_inherited_backend_metadata():
    class InheritedBackend(DefaultBackend):
        pass

    with patch.object(
        registry, "entry_points", return_value=[entry("external", InheritedBackend)]
    ):
        assert isinstance(registry.get_agent_backend("external"), InheritedBackend)


@pytest.mark.parametrize(
    "harness", ["", "x" * 51, "custom.harness", "Custom", "1custom"]
)
@pytest.mark.parametrize("use_as_default", [False, True])
def test_invalid_harness_identifiers_fail_registration(harness, use_as_default):
    class CustomHarnessBackend(DefaultBackend):
        default_harness = harness if use_as_default else "claude_code"
        supported_harnesses = frozenset({"claude_code", harness})

    with (
        patch.object(
            registry,
            "entry_points",
            return_value=[entry("external", CustomHarnessBackend)],
        ),
        pytest.raises(ValueError, match="Invalid harness identifier"),
    ):
        registry.get_agent_backends()


def test_harness_identifier_accepts_maximum_length():
    class CustomHarnessBackend(DefaultBackend):
        default_harness = "a" + "_1" * 24 + "z"
        supported_harnesses = frozenset({default_harness})

    with patch.object(
        registry,
        "entry_points",
        return_value=[entry("external", CustomHarnessBackend)],
    ):
        backend = registry.get_agent_backend("external")
    assert backend.default_harness == CustomHarnessBackend.default_harness


def context() -> SessionTurnContext:
    role = Role(
        type="service",
        service_id="tracecat-api",
        organization_id=uuid4(),
        workspace_id=uuid4(),
    )
    session = AgentSession(
        id=uuid4(),
        workspace_id=role.workspace_id,
        title="Test",
        entity_type=AgentSessionEntity.WORKSPACE_CHAT.value,
        entity_id=role.workspace_id,
        backend_id="external",
        harness_type="claude_code",
    )
    return SessionTurnContext(
        db=AsyncMock(add=Mock(), scalar=AsyncMock(return_value=session)),
        session=session,
        role=role,
        config=AgentConfig(model_name="test", model_provider="anthropic"),
        prompt="Hello",
        run_id=uuid4(),
        stream_id=uuid4(),
    )


def temporal_client() -> tuple[Client, AsyncMock]:
    service = Mock(spec=ServiceClient)
    service.config = ConnectConfig(target_host="localhost:7233", identity="test-client")
    rpc = AsyncMock(return_value=StartWorkflowExecutionResponse(run_id="run-1"))
    service._rpc_call = rpc
    return Client(service, data_converter=get_data_converter()), rpc


@pytest.mark.anyio
async def test_builtin_dispatch_preserves_workflow_contract(feed_events: FeedEvents):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()

    async def start_workflow(*_args, **_kwargs):
        assert isinstance(ctx.db, AsyncMock)
        ctx.db.commit.assert_awaited_once()
        return StartWorkflowExecutionResponse(run_id="run-1")

    rpc.side_effect = start_workflow
    with patch(
        "tracecat.agent.backends.base.get_temporal_client",
        return_value=client,
    ):
        await DefaultBackend().start_turn(ctx)
    assert ctx.session.curr_run_id == ctx.run_id
    assert ctx.session.active_stream_id == ctx.stream_id
    ctx.db.commit.assert_awaited_once()
    assert rpc.await_args is not None
    request = rpc.await_args.args[1]
    (args,) = await client.data_converter.decode(
        list(request.input.payloads), [AgentWorkflowArgs]
    )
    assert args.harness_type == "claude_code"
    assert args.agent_args.active_stream_id == ctx.stream_id
    assert request.workflow_id == f"agent/{ctx.run_id}"
    assert request.workflow_type.name == "DurableAgentWorkflow"
    assert request.priority.priority_key == DefaultBackend.priority.priority_key
    assert request.priority.fairness_key == str(ctx.role.organization_id)
    assert rpc.await_args.kwargs["retry"] is False
    # Recovery waits out this deadline before tombstoning a missing turn.
    assert rpc.await_args.kwargs["timeout"] == timedelta(seconds=30)
    ctx.db.rollback.assert_not_awaited()
    # RUN_STARTED is published by each backend's workflow startup, not duplicated
    # here on the synchronous dispatch path.
    assert feed_events == []


@pytest.mark.anyio
@pytest.mark.parametrize("rejected", [False, True])
async def test_argument_builder_receives_isolated_data_without_database_access(
    rejected,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.tools = ["core.cases.get_case"]
    ctx.session.agent_preset_id = uuid4()
    ctx.session.agent_preset_version_id = uuid4()
    ctx.config.model_settings = {"temperature": 0.2}
    client, rpc = temporal_client()
    if rejected:
        rpc.side_effect = RPCError("Rejected", RPCStatusCode.PERMISSION_DENIED, b"")

    class SnapshotBackend(DefaultBackend):
        async def build_workflow_args(
            self, context: SessionWorkflowContext
        ) -> AgentWorkflowArgs:
            snapshot = context
            assert not hasattr(snapshot, "db")
            assert not hasattr(snapshot, "session")
            assert snapshot.session_id == ctx.session.id
            assert snapshot.backend_id == ctx.session.backend_id
            assert snapshot.tools == tuple(ctx.session.tools or [])
            assert snapshot.agent_preset_id == ctx.session.agent_preset_id
            assert (
                snapshot.agent_preset_version_id == ctx.session.agent_preset_version_id
            )
            assert snapshot.config.model_settings is not None
            snapshot.config.model_settings["temperature"] = 0.8
            assert snapshot.role is not ctx.role
            return await super().build_workflow_args(snapshot)

    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(
            DefaultBackend, "_claim_unstarted_turn", AsyncMock(return_value=True)
        ) as claim,
    ):
        if rejected:
            with pytest.raises(RuntimeError, match="was rejected"):
                await SnapshotBackend().start_turn(ctx)
        else:
            await SnapshotBackend().start_turn(ctx)
    assert claim.await_count == int(rejected)

    assert ctx.config.model_settings == {"temperature": 0.2}
    assert ctx.session.tools == ["core.cases.get_case"]
    # Only shared ownership is staged, even when Temporal rejects the start.
    ctx.db.add.assert_called_once_with(ctx.session)
    rpc.assert_awaited_once()
    assert rpc.await_args is not None
    request = rpc.await_args.args[1]
    (args,) = await client.data_converter.decode(
        list(request.input.payloads), [AgentWorkflowArgs]
    )
    assert args.tools == ctx.session.tools
    assert args.agent_args.config.model_settings == {"temperature": 0.8}


@pytest.mark.anyio
@pytest.mark.parametrize("from_session_id,hop_count", [(None, None), (uuid4(), 2)])
async def test_dispatch_passes_the_prompt_sender_to_the_argument_builder(
    from_session_id: UUID | None, hop_count: int | None
):
    ctx = replace(context(), from_session_id=from_session_id, hop_count=hop_count)
    client, _ = temporal_client()
    seen: list[SessionWorkflowContext] = []

    class SnapshotBackend(DefaultBackend):
        async def build_workflow_args(
            self, context: SessionWorkflowContext
        ) -> AgentWorkflowArgs:
            seen.append(context)
            return await super().build_workflow_args(context)

    with patch("tracecat.agent.backends.base.get_temporal_client", return_value=client):
        await SnapshotBackend().start_turn(ctx)

    (snapshot,) = seen
    assert snapshot.from_session_id == from_session_id
    assert snapshot.hop_count == hop_count


@pytest.mark.anyio
@pytest.mark.parametrize("missing", [False, True])
async def test_dispatch_rejects_missing_or_owned_session_before_preparation(missing):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = uuid4()
    if missing:
        ctx.db.scalar.return_value = None
    backend = DefaultBackend()
    client, rpc = temporal_client()
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "build_workflow_args") as prepare,
        patch.object(backend, "handle", side_effect=TimeoutError),
        pytest.raises(TracecatConflictError),
    ):
        await backend.start_turn(ctx)
    prepare.assert_not_called()
    ctx.db.commit.assert_not_awaited()
    rpc.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome",
    [
        WorkflowExecutionStatus.RUNNING,
        WorkflowExecutionStatus.CONTINUED_AS_NEW,
        None,
        # NOT_FOUND recovery is covered in tests/backends.
        RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""),
        TimeoutError("lookup timed out"),
    ],
)
async def test_turn_admission_preserves_running_or_unconfirmed_ownership(outcome):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    old_run_id, old_stream_id = uuid4(), uuid4()
    ctx.session.curr_run_id = old_run_id
    ctx.session.active_stream_id = old_stream_id
    backend = DefaultBackend()
    client, rpc = temporal_client()
    handle = Mock()
    handle.describe = AsyncMock(return_value=SimpleNamespace(status=outcome))
    if isinstance(outcome, Exception):
        handle.describe.side_effect = outcome
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "handle", return_value=handle),
        patch.object(backend, "get_turn_lifecycle") as lifecycle,
        pytest.raises(TracecatConflictError),
    ):
        await backend.start_turn(ctx)
    lifecycle.assert_not_called()
    assert ctx.session.curr_run_id == old_run_id
    assert ctx.session.active_stream_id == old_stream_id
    ctx.db.commit.assert_not_awaited()
    ctx.db.scalar.assert_awaited_once()
    rpc.assert_not_awaited()


@pytest.mark.anyio
async def test_recovery_rechecks_ownership_after_releasing_the_lock():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = uuid4()
    newer_session = AgentSession(id=ctx.session.id, curr_run_id=uuid4())
    ctx.db.scalar.side_effect = [ctx.session, ctx.session.id, newer_session]
    backend = DefaultBackend()
    client, rpc = temporal_client()
    handle = Mock(
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        )
    )
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "handle", return_value=handle),
        pytest.raises(TracecatConflictError),
    ):
        await backend.start_turn(ctx)
    ctx.db.commit.assert_awaited_once()
    assert ctx.db.scalar.await_count == 3
    assert newer_session.curr_run_id != ctx.run_id
    rpc.assert_not_awaited()


@pytest.mark.anyio
async def test_default_backend_releases_terminal_turn_and_dispatches(
    feed_events: FeedEvents,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    old_run_id = uuid4()
    ctx.session.curr_run_id = old_run_id
    ctx.session.active_stream_id = uuid4()
    released = AgentSession(
        id=ctx.session.id,
        workspace_id=ctx.session.workspace_id,
        title=ctx.session.title,
        entity_type=ctx.session.entity_type,
        entity_id=ctx.session.entity_id,
        backend_id=ctx.session.backend_id,
        harness_type=ctx.session.harness_type,
    )
    # Lock, release UPDATE ... RETURNING, then the re-locked released row.
    ctx.db.scalar.side_effect = [ctx.session, ctx.session.id, released]
    backend = DefaultBackend()
    client, rpc = temporal_client()
    handle = Mock(
        describe=AsyncMock(
            return_value=SimpleNamespace(status=WorkflowExecutionStatus.COMPLETED)
        )
    )
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "handle", return_value=handle),
        patch.object(
            backend,
            "retains_terminal_ownership",
            wraps=backend.retains_terminal_ownership,
        ) as retains,
    ):
        await backend.start_turn(ctx)
    retains.assert_awaited_once_with(ctx, old_run_id)
    assert ctx.db.commit.await_count == 2
    assert released.curr_run_id == ctx.run_id
    rpc.assert_awaited_once()
    assert feed_events == [
        (SessionFeedEventType.RUN_FINISHED, old_run_id, None),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "consulted"),
    [
        (WorkflowExecutionStatus.COMPLETED, True),
        (WorkflowExecutionStatus.CANCELED, True),
        (WorkflowExecutionStatus.FAILED, True),
        (WorkflowExecutionStatus.TERMINATED, True),
        (WorkflowExecutionStatus.TIMED_OUT, True),
        (WorkflowExecutionStatus.RUNNING, False),
    ],
)
async def test_backend_can_retain_ownership_of_terminal_turn(
    status, consulted, feed_events: FeedEvents
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    old_run_id, old_stream_id = uuid4(), uuid4()
    ctx.session.curr_run_id = old_run_id
    ctx.session.active_stream_id = old_stream_id
    checked: list[tuple[AgentSession, UUID]] = []

    class RetainingBackend(DefaultBackend):
        async def retains_terminal_ownership(
            self, context: SessionTurnContext, run_id: UUID
        ) -> bool:
            checked.append((context.session, run_id))
            return True

    backend = RetainingBackend()
    client, rpc = temporal_client()
    handle = Mock(describe=AsyncMock(return_value=SimpleNamespace(status=status)))
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "handle", return_value=handle),
        patch.object(backend, "build_workflow_args") as prepare,
        pytest.raises(TracecatConflictError),
    ):
        await backend.start_turn(ctx)
    assert checked == ([(ctx.session, old_run_id)] if consulted else [])
    prepare.assert_not_called()
    assert ctx.session.curr_run_id == old_run_id
    assert ctx.session.active_stream_id == old_stream_id
    ctx.db.scalar.assert_awaited_once()
    ctx.db.commit.assert_not_awaited()
    rpc.assert_not_awaited()
    assert feed_events == []


@pytest.mark.anyio
async def test_preparation_failure_does_not_reserve_or_dispatch():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    backend = DefaultBackend()
    client, rpc = temporal_client()
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "build_workflow_args", side_effect=ValueError("invalid")),
        pytest.raises(RuntimeError, match="before dispatch"),
    ):
        await backend.start_turn(ctx)
    assert ctx.session.curr_run_id is None
    ctx.db.commit.assert_not_awaited()
    ctx.db.rollback.assert_awaited_once()
    rpc.assert_not_awaited()


@pytest.mark.anyio
async def test_a_refused_turn_input_keeps_its_validation_error():
    """A backend refusing the input (such as peer text) reports it, not a crash."""
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    backend = DefaultBackend()
    client, rpc = temporal_client()
    refusal = TracecatValidationError("PEER_TEXT_REFUSED")
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(backend, "build_workflow_args", side_effect=refusal),
        pytest.raises(TracecatValidationError) as exc,
    ):
        await backend.start_turn(ctx)
    assert exc.value is refusal
    assert ctx.session.curr_run_id is None
    ctx.db.commit.assert_not_awaited()
    ctx.db.rollback.assert_awaited_once()
    rpc.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_dispatch_cancellation_rolls_back_only_before_commit(after_commit):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    backend = DefaultBackend()
    client, rpc = temporal_client()
    if after_commit:
        rpc.side_effect = asyncio.CancelledError
    else:
        ctx.db.commit.side_effect = asyncio.CancelledError
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        pytest.raises(asyncio.CancelledError),
    ):
        await backend.start_turn(ctx)
    if after_commit:
        ctx.db.rollback.assert_not_awaited()
        rpc.assert_awaited_once()
    else:
        ctx.db.rollback.assert_awaited_once()
        rpc.assert_not_awaited()


@pytest.mark.anyio
async def test_service_dispatches_resolved_config_and_propagates_uncertainty():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    provider = Mock(spec=DefaultBackend)
    provider.start_turn = AsyncMock(side_effect=SessionDispatchUncertain("uncertain"))

    @contextlib.asynccontextmanager
    async def configuration(_):
        yield ctx.config

    with (
        patch.object(service, "validate_turn_request", return_value=ctx.session),
        patch.object(service, "_build_agent_config", configuration),
        patch(
            "tracecat.agent.session.service.get_agent_backend", return_value=provider
        ) as resolve,
        pytest.raises(SessionDispatchUncertain),
    ):
        await service.run_turn(
            ctx.session.id,
            BasicChatRequest(message="Hello"),
            active_stream_id=ctx.stream_id,
            is_first_prompt=False,
        )
    resolve.assert_called_once_with("external", harness_type="claude_code")
    submitted = provider.start_turn.await_args.args[0]  # ty: ignore[missing-union-attribute]
    assert submitted.prompt == "Hello"
    assert submitted.stream_id == ctx.stream_id
    # A copilot session's replies render case mentions, so it learns the format.
    assert submitted.config == replace(ctx.config, instructions=ARTIFACT_MENTION_PROMPT)
    assert submitted.role.workspace_id == ctx.role.workspace_id
    # Reservation belongs to dispatch; the service must not clear an uncertain turn.
    ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_session_creation_and_backend_changes_fail_before_database_writes():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    with pytest.raises(TracecatValidationError):
        await service.create_session(
            AgentSessionCreate(
                entity_type=AgentSessionEntity.WORKSPACE_CHAT,
                entity_id=uuid4(),
                backend_id="missing",
            )
        )
    with pytest.raises(TracecatValidationError):
        await service.update_session(
            ctx.session, params=AgentSessionUpdate(backend_id="oss")
        )
    with pytest.raises(TracecatValidationError):
        await service.update_session(
            ctx.session, params=AgentSessionUpdate(harness_type=None)
        )
    ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_lifecycle_and_cancel_use_selected_backend():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = Mock(spec=DefaultBackend)
    provider.get_turn_lifecycle = AsyncMock(return_value=TurnLifecycle.RUNNING)
    provider.get_turn_lifecycle_for_control = AsyncMock(
        return_value=TurnLifecycle.RUNNING
    )
    provider.cancel = AsyncMock()
    with (
        patch.object(service, "get_session", return_value=ctx.session),
        patch.object(service, "require_entitlement", return_value=None),
        patch(
            "tracecat.agent.session.service.get_agent_backend", return_value=provider
        ),
        patch(
            "tracecat.agent.session.service.find_agent_backend", return_value=provider
        ),
    ):
        result = await service.get_turn_lifecycle(ctx.session)
        assert result.lifecycle == TurnLifecycle.RUNNING
        await service.request_cancel(ctx.session.id)
    provider.get_turn_lifecycle.assert_awaited_with(ctx.run_id)
    provider.get_turn_lifecycle_for_control.assert_awaited_with(ctx.run_id)
    provider.cancel.assert_awaited_once_with(ctx.run_id)


def _control_provider(
    *,
    steering: bool = True,
    withdrawing: bool = True,
    lifecycle: TurnLifecycle = TurnLifecycle.RUNNING,
) -> Mock:
    provider = Mock(spec=DefaultBackend)
    provider.steering = steering
    provider.withdrawing = withdrawing
    provider.get_turn_lifecycle = AsyncMock(return_value=lifecycle)
    provider.get_turn_lifecycle_for_control = AsyncMock(return_value=lifecycle)
    provider.turn_start_state = AsyncMock(return_value="missing")
    provider.steer = AsyncMock(return_value=True)
    provider.withdraw = AsyncMock(return_value=WithdrawResult())
    provider.cancel = AsyncMock()
    return provider


@contextlib.contextmanager
def _patched_control(
    service: AgentSessionService, ctx: SessionTurnContext, provider: Mock
) -> Iterator[None]:
    """Route the service to `provider`."""
    with (
        patch.object(service, "get_session", return_value=ctx.session),
        patch.object(service, "has_pending_approvals", AsyncMock(return_value=False)),
        patch.object(service, "_delivered_steer", AsyncMock(return_value=None)),
        patch.object(service, "require_entitlement", AsyncMock(return_value=None)),
        patch(
            "tracecat.agent.session.service.get_agent_backend", return_value=provider
        ),
        patch(
            "tracecat.agent.session.service.find_agent_backend", return_value=provider
        ),
    ):
        yield


@pytest.mark.anyio
async def test_steer_control_delegates_to_the_backend():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    user = Role(
        type="user",
        user_id=uuid4(),
        service_id="tracecat-api",
        organization_id=ctx.role.organization_id,
        workspace_id=ctx.role.workspace_id,
    )
    service = AgentSessionService(ctx.db, user)
    provider = _control_provider()
    provider.steer = AsyncMock(return_value=True)
    request = AgentSteerControl(
        type="steer", id=uuid4(), text="Focus on the newest alert"
    )
    with (
        _patched_control(service, ctx, provider),
        patch.object(
            service, "require_entitlement", AsyncMock(return_value=None)
        ) as require_entitlement,
    ):
        receipt = await service.control(ctx.session.id, request)
    # A workspace chat steers only with the Workspace Chat entitlement.
    require_entitlement.assert_awaited_once_with(Entitlement.WORKSPACE_CHAT)
    # Session-scoped idempotency belongs to the backend; no steer-to-run binding.
    # The steer carries its own sender and origin, not the turn's.
    provider.steer.assert_awaited_once_with(
        ctx.run_id,
        request.id,
        request.text,
        author_id=user.user_id,
        origin=UserMessageOrigin.TRACECAT,
    )
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=ctx.run_id,
        status="accepted",
    )


@pytest.mark.anyio
async def test_steer_control_returns_rejected_when_backend_records_rejection():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider()
    provider.steer = AsyncMock(return_value=False)
    request = AgentSteerControl(type="steer", id=uuid4(), text="Focus")
    start_message = AsyncMock()
    with (
        _patched_control(service, ctx, provider),
        patch.object(
            service,
            "_delivered_steer",
            AsyncMock(side_effect=[None, (ctx.run_id, "rejected")]),
        ),
        patch.object(service, "start_message", start_message),
    ):
        receipt = await service.control(ctx.session.id, request)
    start_message.assert_not_awaited()
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=ctx.run_id,
        status="rejected",
    )


@pytest.mark.anyio
async def test_steer_control_into_running_subagent_still_works():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.spawned_by_session_id = uuid4()
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(lifecycle=TurnLifecycle.RUNNING)
    request = AgentSteerControl(type="steer", id=uuid4(), text="Narrow search")
    with _patched_control(service, ctx, provider):
        receipt = await service.control(ctx.session.id, request)
    provider.steer.assert_awaited_once()
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=ctx.run_id,
        status="accepted",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("target_ids", [None, [uuid4(), uuid4()]])
@pytest.mark.parametrize(
    "withdrawn,too_late,status",
    [
        ((UUID(int=1), UUID(int=2)), (), "withdrawn"),
        ((UUID(int=1),), (UUID(int=3),), "withdrawn"),
        ((), (UUID(int=3),), "too_late"),
        # Nothing pending: a successful no-op.
        ((), (), "withdrawn"),
    ],
)
async def test_withdraw_control_reports_withdrawn_and_too_late(
    target_ids: list[UUID] | None,
    withdrawn: tuple[UUID, ...],
    too_late: tuple[UUID, ...],
    status: AgentControlStatus,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider()
    provider.withdraw = AsyncMock(
        return_value=WithdrawResult(withdrawn=withdrawn, too_late=too_late)
    )
    request = AgentWithdrawControl(type="withdraw", id=uuid4(), target_ids=target_ids)
    with _patched_control(service, ctx, provider):
        receipt = await service.control(ctx.session.id, request)
    provider.withdraw.assert_awaited_once_with(ctx.run_id, request.id, target_ids)
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="withdraw",
        run_id=ctx.run_id,
        status=status,
        withdrawn=list(withdrawn),
        too_late=list(too_late),
    )


@pytest.mark.anyio
async def test_cancel_control_uses_the_cancel_route_method():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider()
    request = AgentCancelControl(type="cancel", id=uuid4())
    with (
        _patched_control(service, ctx, provider),
        patch.object(
            service, "request_cancel", wraps=service.request_cancel
        ) as request_cancel,
    ):
        receipt = await service.control(ctx.session.id, request)
    request_cancel.assert_awaited_once_with(ctx.session.id)
    provider.cancel.assert_awaited_once_with(ctx.run_id)
    assert receipt == AgentControlReceipt(
        id=request.id, type="cancel", run_id=ctx.run_id, status="accepted"
    )


def _control_request(control: str) -> AgentSteerControl | AgentWithdrawControl:
    if control == "steer":
        return AgentSteerControl(type="steer", id=uuid4(), text="Stop")
    return AgentWithdrawControl(type="withdraw", id=uuid4())


@pytest.mark.anyio
@pytest.mark.parametrize("control", ["steer", "withdraw"])
async def test_controls_need_the_capability(control: str):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(
        steering=False, withdrawing=False, lifecycle=TurnLifecycle.RUNNING
    )
    with (
        _patched_control(service, ctx, provider),
        pytest.raises(TracecatConflictError),
    ):
        await service.control(ctx.session.id, _control_request(control))
    provider.steer.assert_not_awaited()
    provider.withdraw.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("control", ["withdraw", "cancel"])
@pytest.mark.parametrize("lifecycle", [TurnLifecycle.COMPLETED, TurnLifecycle.NONE])
async def test_withdraw_and_cancel_need_a_running_turn(
    control: str, lifecycle: TurnLifecycle
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = None if lifecycle is TurnLifecycle.NONE else ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(lifecycle=lifecycle)
    request = (
        AgentCancelControl(type="cancel", id=uuid4())
        if control == "cancel"
        else AgentWithdrawControl(type="withdraw", id=uuid4())
    )
    with (
        _patched_control(service, ctx, provider),
        pytest.raises(TracecatConflictError, match="does not have an active turn"),
    ):
        await service.control(ctx.session.id, request)
    provider.withdraw.assert_not_awaited()
    provider.cancel.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("lifecycle", [TurnLifecycle.COMPLETED, TurnLifecycle.NONE])
async def test_steer_control_starts_a_turn_when_no_turn_is_running(
    lifecycle: TurnLifecycle,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = None if lifecycle is TurnLifecycle.NONE else ctx.run_id
    user = Role(
        type="user",
        user_id=uuid4(),
        service_id="tracecat-api",
        organization_id=ctx.role.organization_id,
        workspace_id=ctx.role.workspace_id,
    )
    service = AgentSessionService(ctx.db, user)
    provider = _control_provider(lifecycle=lifecycle)
    page_context = ChatPageContext(kind="form", id=uuid4())
    request = AgentSteerControl(
        type="steer",
        id=uuid4(),
        text="Follow up on the alert",
        page_context=page_context,
    )
    started_run_id = uuid4()
    start_message = AsyncMock(return_value=RunStarted(run_id=started_run_id))
    with (
        _patched_control(service, ctx, provider),
        patch.object(service, "start_message", start_message),
    ):
        receipt = await service.control(ctx.session.id, request)
    provider.steer.assert_not_awaited()
    start_message.assert_awaited_once_with(
        ctx.session.id,
        text=request.text,
        request_id=str(request.id),
        page_context=page_context,
        author_id=user.user_id,
        origin=UserMessageOrigin.TRACECAT,
        steer_request_id=str(request.id),
    )
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=started_run_id,
        status="started",
    )


@pytest.mark.anyio
async def test_steer_control_falls_back_to_start_when_closing_turn_rejects():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(lifecycle=TurnLifecycle.RUNNING)
    provider.steer = AsyncMock(side_effect=AgentControlRejected("closing"))
    request = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
    started_run_id = uuid4()
    start_message = AsyncMock(return_value=RunStarted(run_id=started_run_id))
    with (
        _patched_control(service, ctx, provider),
        patch.object(service, "start_message", start_message),
    ):
        receipt = await service.control(ctx.session.id, request)
    provider.steer.assert_awaited_once()
    start_message.assert_awaited_once()
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=started_run_id,
        status="started",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", ["declined", "rejected"])
async def test_steer_control_waits_for_closing_turn_to_release_before_starting(
    refusal: str,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(lifecycle=TurnLifecycle.RUNNING)
    provider.steer = (
        AsyncMock(return_value=False)
        if refusal == "declined"
        else AsyncMock(side_effect=AgentControlRejected("settling"))
    )
    request = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
    started_run_id = uuid4()
    start_message = AsyncMock(
        side_effect=[
            SessionTurnActiveError(ctx.run_id),
            RunStarted(run_id=started_run_id),
        ]
    )
    with (
        _patched_control(service, ctx, provider),
        patch("tracecat.agent.session.service._STEER_SETTLE_BACKOFF_SECONDS", 0),
        patch.object(service, "start_message", start_message),
    ):
        receipt = await service.control(ctx.session.id, request)
    provider.steer.assert_awaited_once()
    assert start_message.await_count == 2
    assert receipt == AgentControlReceipt(
        id=request.id,
        type="steer",
        run_id=started_run_id,
        status="started",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", ["declined", "rejected"])
async def test_steer_control_raises_uncertain_when_same_turn_stays_active_past_wait(
    refusal: str,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider(lifecycle=TurnLifecycle.RUNNING)
    provider.steer = (
        AsyncMock(return_value=False)
        if refusal == "declined"
        else AsyncMock(side_effect=AgentControlRejected("refused"))
    )
    request = AgentSteerControl(type="steer", id=uuid4(), text="Follow up")
    start_message = AsyncMock(side_effect=SessionTurnActiveError(ctx.run_id))
    with (
        _patched_control(service, ctx, provider),
        patch("tracecat.agent.session.service._STEER_SETTLE_BACKOFF_SECONDS", 0),
        patch.object(service, "start_message", start_message),
        pytest.raises(AgentControlUncertain),
    ):
        await service.control(ctx.session.id, request)
    provider.steer.assert_awaited_once()
    assert start_message.await_count == 5


@pytest.mark.anyio
@pytest.mark.parametrize("control", ["steer", "withdraw", "cancel"])
async def test_controlling_an_unavailable_backend_is_a_conflict(control: str):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    # Installed, so the turn still reads as running, but disabled for new calls.
    provider = _control_provider()
    request = (
        AgentCancelControl(type="cancel", id=uuid4())
        if control == "cancel"
        else _control_request(control)
    )
    with (
        patch.object(service, "get_session", return_value=ctx.session),
        patch.object(service, "require_entitlement", return_value=None),
        patch(
            "tracecat.agent.session.service.find_agent_backend", return_value=provider
        ),
        patch(
            "tracecat.agent.session.service.get_agent_backend",
            side_effect=TracecatValidationError("Agent backend is unavailable"),
        ),
        pytest.raises(TracecatConflictError, match="unavailable"),
    ):
        await service.control(ctx.session.id, request)
    provider.cancel.assert_not_awaited()


def test_a_steer_needs_text():
    steer = AgentSteerControl(type="steer", id=uuid4(), text=" Stop ")
    assert steer.text == "Stop"
    assert steer.page_context is None
    with pytest.raises(ValidationError):
        AgentSteerControl(type="steer", id=uuid4(), text=" \n ")


def test_steer_page_context_matches_chat_page_context_validation():
    form_id = uuid4()
    steer = AgentSteerControl.model_validate(
        {
            "type": "steer",
            "id": str(uuid4()),
            "text": "Check this form",
            "page_context": {"kind": "form", "id": str(form_id)},
        }
    )
    assert steer.page_context == ChatPageContext(kind="form", id=form_id)
    for bad in [
        {"kind": "case", "id": str(form_id)},
        {"kind": "form", "id": "not-a-uuid"},
        {"kind": "form", "id": str(form_id), "extra": "nope"},
    ]:
        with pytest.raises(ValidationError):
            AgentSteerControl.model_validate(
                {
                    "type": "steer",
                    "id": str(uuid4()),
                    "text": "Check this form",
                    "page_context": bad,
                }
            )


def test_control_requests_are_tagged_by_type():
    adapter = TypeAdapter[AgentControlRequest](AgentControlRequest)
    request_id = uuid4()
    withdraw = adapter.validate_python({"type": "withdraw", "id": str(request_id)})
    # No targets means every pending steer and queued message.
    assert withdraw == AgentWithdrawControl(
        type="withdraw", id=request_id, target_ids=None
    )
    assert isinstance(
        adapter.validate_python({"type": "cancel", "id": str(request_id)}),
        AgentCancelControl,
    )
    with pytest.raises(ValidationError):
        adapter.validate_python({"type": "pause", "id": str(request_id)})


@pytest.mark.parametrize(
    "flag,method",
    [("steering", "steer"), ("enqueuing", "enqueue"), ("withdrawing", "withdraw")],
)
def test_discovery_rejects_a_control_flag_without_its_method(flag: str, method: str):
    backend = type("Uncontrollable", (DefaultBackend,), {flag: True})

    with (
        patch.object(
            registry, "entry_points", return_value=[entry("external", backend)]
        ),
        pytest.raises(TypeError, match=rf"external: {flag} requires an? {method}"),
    ):
        registry.get_agent_backends()


@pytest.mark.anyio
async def test_backends_do_not_steer_enqueue_or_withdraw_by_default():
    assert DefaultBackend.steering is False
    assert DefaultBackend.enqueuing is False
    assert DefaultBackend.withdrawing is False
    with pytest.raises(AgentControlRejected):
        await DefaultBackend().steer(
            uuid4(), uuid4(), "Stop", author_id=None, origin=UserMessageOrigin.TRACECAT
        )
    with pytest.raises(AgentControlRejected):
        await DefaultBackend().enqueue(
            uuid4(),
            uuid4(),
            "Next",
            author_id=None,
            origin=UserMessageOrigin.TRACECAT,
            run_as_user_id=uuid4(),
            from_session_id=uuid4(),
            hop_count=1,
        )
    with pytest.raises(AgentControlRejected):
        await DefaultBackend().withdraw(uuid4(), uuid4(), None)


@pytest.mark.anyio
async def test_caller_owned_dispatch_needs_a_backend_that_returns_results():
    class NoCallerTurnsBackend(DefaultBackend):
        caller_owned_turns = False

    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    with (
        patch.object(service, "validate_turn_request", return_value=ctx.session),
        patch(
            "tracecat.agent.session.service.get_agent_backend",
            return_value=NoCallerTurnsBackend(),
        ),
    ):
        with pytest.raises(TracecatValidationError, match="caller-owned"):
            await service.prepare_new_turn(ctx.session.id, "Hello")
    ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("preparation_fails", [False, True])
async def test_fork_delegates_to_required_backend_operation(preparation_fails):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    provider = Mock(spec=DefaultBackend)
    db = ctx.db
    fork_id = uuid4()

    async def flush_fork() -> None:
        fork = db.add.call_args.args[0]
        assert fork.id is None
        fork.id = fork_id

    async def prepare_fork(context: SessionForkContext) -> None:
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()
        assert context.fork.id == fork_id
        if preparation_fails:
            raise ValueError("Unable to prepare fork")

    db.flush.side_effect = flush_fork
    provider.prepare_fork = AsyncMock(side_effect=prepare_fork)
    result = Mock()
    result.tuples.return_value.one_or_none.return_value = (ctx.session, None)
    db.execute.return_value = result
    with patch(
        "tracecat.agent.session.service.get_agent_backend", return_value=provider
    ):
        if not preparation_fails:
            fork = await service.fork_session(ctx.session.id)
            assert fork.backend_id == ctx.session.backend_id
            assert fork.spawned_by_session_id is None
            assert fork.forked_from_session_id == ctx.session.id
            ctx.db.commit.assert_awaited_once()
            submitted = provider.prepare_fork.await_args.args[0]  # ty: ignore[missing-union-attribute]
            assert submitted.db is ctx.db
            assert submitted.parent is ctx.session
            assert submitted.fork is fork
            assert fork.id is not None
            assert submitted.role is ctx.role
        else:
            with pytest.raises(ValueError, match="Unable to prepare fork"):
                await service.fork_session(ctx.session.id)
            ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "outcome",
    [
        "cleaned",
        "cleanup_fails",
        "cleanup_hangs",
        "cleanup_cancels",
        "preparation_fails",
    ],
)
async def test_delete_lets_the_backend_prepare_and_clean_up(outcome: str):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    db = ctx.db
    service = AgentSessionService(db, ctx.role)
    provider = Mock(spec=DefaultBackend)

    async def hang() -> None:
        await asyncio.Event().wait()

    cleanup = AsyncMock(
        side_effect={
            "cleanup_fails": RuntimeError("unreachable"),
            "cleanup_hangs": hang,
            "cleanup_cancels": asyncio.CancelledError(),
        }.get(outcome)
    )

    async def prepare_delete(context: SessionDeleteContext) -> AsyncMock:
        assert (context.db, context.session, context.role) == (
            db,
            ctx.session,
            ctx.role,
        )
        db.delete.assert_not_awaited()
        if outcome == "preparation_fails":
            raise TracecatConflictError("Session is busy")
        return cleanup

    async def committed() -> None:
        db.delete.assert_awaited_once_with(ctx.session)
        cleanup.assert_not_awaited()

    provider.prepare_delete = AsyncMock(side_effect=prepare_delete)
    db.commit.side_effect = committed
    with (
        patch(
            "tracecat.agent.session.service.find_agent_backend", return_value=provider
        ) as find,
        patch("tracecat.agent.session.service.SESSION_CLEANUP_TIMEOUT_SECONDS", 0.01),
        patch("tracecat.agent.session.service.logger") as logger,
    ):
        if outcome == "preparation_fails":
            with pytest.raises(TracecatConflictError):
                await service.delete_session(ctx.session)
            db.delete.assert_not_awaited()
            db.commit.assert_not_awaited()
            cleanup.assert_not_awaited()
        else:
            # A failed, hung or cancelled cleanup is logged; the delete has committed.
            await service.delete_session(ctx.session)
            cleanup.assert_awaited_once_with()
        warned = [
            call.kwargs.get("error_type")
            for call in logger.warning.call_args_list
            if call.args == ("Agent session cleanup failed",)
        ]
        assert (
            warned
            == {
                "cleaned": [],
                "cleanup_fails": ["RuntimeError"],
                "cleanup_hangs": ["TimeoutError"],
                "cleanup_cancels": ["CancelledError"],
                "preparation_fails": [],
            }[outcome]
        )
    find.assert_called_once_with(ctx.session.backend_id)


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["cleanup", "commit"])
async def test_a_cancelled_delete_still_finishes_its_cleanup(phase: str):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    started, release = asyncio.Event(), asyncio.Event()
    finished: list[bool] = []

    async def pause() -> None:
        started.set()
        await release.wait()
        finished.append(True)

    if phase == "commit":
        ctx.db.commit.side_effect = pause
        cleanup = AsyncMock()
    else:
        cleanup = AsyncMock(side_effect=pause)

    provider = Mock(spec=DefaultBackend)
    provider.prepare_delete = AsyncMock(return_value=cleanup)
    with patch(
        "tracecat.agent.session.service.find_agent_backend", return_value=provider
    ):
        deleting = asyncio.ensure_future(service.delete_session(ctx.session))
        await started.wait()
        deleting.cancel()
        await asyncio.sleep(0)
        assert not deleting.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await deleting
    cleanup.assert_awaited_once_with()
    assert finished == [True]
    ctx.db.commit.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("installed", [True, False])
async def test_delete_needs_no_cleanup_from_the_builtin_or_a_missing_backend(
    installed: bool,
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    service = AgentSessionService(ctx.db, ctx.role)
    with patch(
        "tracecat.agent.session.service.find_agent_backend",
        return_value=DefaultBackend() if installed else None,
    ):
        await service.delete_session(ctx.session)
    ctx.db.delete.assert_awaited_once_with(ctx.session)
    ctx.db.commit.assert_awaited_once()


def test_backend_contract_requires_fork_preparation():
    class NoForkBackend(AgentBackend[None, None]):
        async def build_workflow_args(self, context: SessionWorkflowContext) -> None:
            return None

    with (
        patch.object(
            registry, "entry_points", return_value=[entry("external", NoForkBackend)]
        ),
        pytest.raises(TypeError, match="prepare_fork"),
    ):
        registry.get_agent_backends()


@pytest.mark.anyio
async def test_builtin_fork_copies_snapshot_without_mutating_parent():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    ctx.session.work_dir_snapshot = {"files": {"example.txt": "original"}}
    service = AgentSessionService(ctx.db, ctx.role)
    result = Mock()
    result.tuples.return_value.one_or_none.return_value = (ctx.session, None)
    ctx.db.execute.return_value = result
    with patch(
        "tracecat.agent.session.service.get_agent_backend",
        return_value=DefaultBackend(),
    ):
        fork = await service.fork_session(ctx.session.id)
    assert fork.work_dir_snapshot == ctx.session.work_dir_snapshot
    assert fork.work_dir_snapshot is not ctx.session.work_dir_snapshot
    assert fork.work_dir_snapshot is not None
    fork.work_dir_snapshot["files"]["example.txt"] = "changed"
    assert ctx.session.work_dir_snapshot == {"files": {"example.txt": "original"}}


@pytest.mark.anyio
async def test_forked_reviewer_config_keeps_its_source_presets_key(
    provider_credentials: AsyncMock,
):
    """A fork resolves its source preset's bound key or block; an unconfigured row is dropped."""
    ctx = context()
    source_preset_id = uuid4()
    source = AgentSession(
        id=uuid4(),
        workspace_id=ctx.role.workspace_id,
        title="Source",
        entity_type=AgentSessionEntity.WORKFLOW.value,
        entity_id=uuid4(),
        agent_preset_id=source_preset_id,
        backend_id="external",
        harness_type="claude_code",
    )
    fork = AgentSession(
        id=uuid4(),
        workspace_id=ctx.role.workspace_id,
        title="Source (continued)",
        entity_type=AgentSessionEntity.WORKFLOW.value,
        entity_id=source.entity_id,
        agent_preset_id=None,
        forked_from_session_id=source.id,
        backend_id="external",
        harness_type="claude_code",
    )
    catalog_id = uuid4()
    preset_config = AgentConfig(
        model_name="gpt-5",
        model_provider="openai",
        catalog_id=catalog_id,
        preset_id=source_preset_id,
    )
    # Resolution drops a preset run's unconfigured row.
    provider_credentials.return_value = ResolvedProviderCredentials(
        source=ProviderCredentialSource.WORKSPACE_KEY,
        provider="openai",
        values={"OPENAI_API_KEY": "synthetic"},
    )

    service = AgentSessionService(ctx.db, ctx.role)
    with (
        patch.object(service, "get_session", AsyncMock(return_value=source)),
        patch.object(
            AgentPresetService,
            "resolve_agent_preset_config",
            AsyncMock(return_value=preset_config),
        ),
        patch.object(
            AgentManagementService,
            "with_preset_config",
            Mock(
                side_effect=AssertionError("The fork never loads the preset's config")
            ),
        ),
    ):
        async with service._build_agent_config(fork) as config:
            fork_config = config
    snapshot = workflow_context(replace(ctx, session=fork, config=fork_config))
    builtin_args = await DefaultBackend().build_workflow_args(snapshot)

    assert (fork_config.preset_id, fork_config.catalog_id) == (source_preset_id, None)
    assert provider_credentials.await_args_list == [
        call(
            "openai", preset_id=source_preset_id, catalog_id=catalog_id, preset_run=True
        )
    ]
    # The fork runs without the preset's tools; only its credentials carry over.
    assert snapshot.agent_preset_id is None
    assert builtin_args.agent_args.config is not None
    assert builtin_args.agent_args.config.preset_id == source_preset_id


@pytest.mark.anyio
async def test_backend_and_harness_are_independent_and_defaults_resolve_internally():
    ctx = context()
    service = AgentSessionService(ctx.db, ctx.role)

    class CustomHarnessBackend(DefaultBackend):
        default_harness = "custom_harness"
        supported_harnesses = frozenset({"custom_harness", "another_harness"})

    provider = CustomHarnessBackend()
    with patch.object(
        registry, "entry_points", return_value=[entry("ee", lambda: provider)]
    ):
        created = await service.create_session(
            AgentSessionCreate(
                backend_id="ee",
                entity_type=AgentSessionEntity.WORKSPACE_CHAT,
                entity_id=uuid4(),
            )
        )
        assert created.backend_id == "ee"
        assert created.harness_type == "custom_harness"
        assert (
            registry.get_agent_backend("ee", harness_type="another_harness") is provider
        )
        with pytest.raises(TracecatValidationError, match="unsupported"):
            registry.get_agent_backend("oss", harness_type="custom_harness")
        with pytest.raises(TracecatValidationError):
            await service.update_session(
                created, params=AgentSessionUpdate(backend_id=None)
            )
        with pytest.raises(TracecatValidationError):
            await service.update_session(
                created, params=AgentSessionUpdate(harness_type="another_harness")
            )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TypeError("private SDK details"),
        ValueError("private SDK details"),
        RuntimeError("private SDK details"),
        TemporalPayloadCodecError("private SDK details"),
    ],
)
async def test_local_encoding_failure_rolls_back_preparation(error):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    codec = Mock(spec=PayloadCodec)
    codec.encode = AsyncMock(side_effect=error)
    client = Client(
        **{
            **client.config(),
            "data_converter": replace(client.data_converter, payload_codec=codec),
        }  # ty: ignore[invalid-argument-type]
    )
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        pytest.raises(RuntimeError) as caught,
    ):
        await DefaultBackend().start_turn(ctx)
    assert not isinstance(caught.value, SessionDispatchUncertain)
    assert caught.value.__context__ is None
    assert "private SDK details" not in str(caught.value)
    ctx.db.rollback.assert_awaited_once()
    ctx.db.commit.assert_not_awaited()
    rpc.assert_not_awaited()


@pytest.mark.anyio
async def test_real_client_encoding_failure_releases_reservation_before_rpc():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, dispatch = temporal_client()
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch("tracecat.dsl._converter.orjson.dumps", side_effect=TypeError("invalid")),
        pytest.raises(RuntimeError) as caught,
    ):
        await DefaultBackend().start_turn(ctx)
    assert not isinstance(caught.value, SessionDispatchUncertain)
    assert caught.value.__context__ is None
    dispatch.assert_not_awaited()
    ctx.db.rollback.assert_awaited_once()
    ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status",
    [
        RPCStatusCode.INVALID_ARGUMENT,
        RPCStatusCode.NOT_FOUND,
        RPCStatusCode.PERMISSION_DENIED,
        RPCStatusCode.FAILED_PRECONDITION,
        RPCStatusCode.OUT_OF_RANGE,
        RPCStatusCode.UNIMPLEMENTED,
        RPCStatusCode.UNAUTHENTICATED,
    ],
)
async def test_rpc_rejection_releases_reservation_without_raw_exception_context(
    status, feed_events: FeedEvents
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    rpc.side_effect = RPCError("private SDK details", status, b"")
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(
            DefaultBackend, "_claim_unstarted_turn", AsyncMock(return_value=True)
        ) as claim,
        pytest.raises(RuntimeError, match="was rejected") as caught,
    ):
        await DefaultBackend().start_turn(ctx)
    claim.assert_awaited_once_with(ctx.run_id, client)
    assert not isinstance(caught.value, SessionDispatchUncertain)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert ctx.db.scalar.await_count == 2
    assert ctx.db.commit.await_count == 2
    ctx.db.rollback.assert_not_awaited()
    rpc.assert_awaited_once()
    assert rpc.await_args is not None
    assert rpc.await_args.kwargs["retry"] is False
    assert feed_events == [(SessionFeedEventType.RUN_FINISHED, ctx.run_id, None)]
    assert feed_events.destinations == [(ctx.session.workspace_id, ctx.session.id)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", ["claim_refused", "claim", "execute", "commit", "ownership_changed"]
)
async def test_rejection_cleanup_failure_preserves_uncertainty(failure):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    rpc.side_effect = RPCError(
        "private SDK details", RPCStatusCode.INVALID_ARGUMENT, b""
    )
    if failure == "execute":
        ctx.db.scalar.side_effect = [ctx.session, RuntimeError("private DB details")]
    elif failure == "commit":
        ctx.db.commit.side_effect = [None, RuntimeError("private DB details")]
    elif failure == "ownership_changed":
        ctx.db.scalar.side_effect = [ctx.session, None]
    claim = AsyncMock(return_value=failure != "claim_refused")
    if failure == "claim":
        claim.side_effect = RuntimeError("private claim details")
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(DefaultBackend, "_claim_unstarted_turn", claim),
        pytest.raises(SessionDispatchUncertain) as caught,
    ):
        await DefaultBackend().start_turn(ctx)
    claim.assert_awaited_once_with(ctx.run_id, client)
    # A refused or failed claim never releases the reservation.
    assert ctx.db.scalar.await_count == (1 if "claim" in failure else 2)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert "private" not in str(caught.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", [None, "rollback", "execute", "commit", "ownership"]
)
async def test_commit_failure_reconciles_with_a_fresh_session(
    failure, feed_events: FeedEvents
):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    ctx.db.commit.side_effect = ConnectionError("private commit details")
    cleanup_db = AsyncMock()
    cleanup_db.scalar.return_value = ctx.session.id
    if failure == "rollback":
        ctx.db.rollback.side_effect = ConnectionError("broken connection")
    elif failure == "execute":
        cleanup_db.scalar.side_effect = ConnectionError("cleanup unavailable")
    elif failure == "commit":
        cleanup_db.commit.side_effect = ConnectionError("cleanup acknowledgement lost")
    elif failure == "ownership":
        cleanup_db.scalar.return_value = None

    @contextlib.asynccontextmanager
    async def cleanup_session():
        assert isinstance(ctx.db, AsyncMock)
        ctx.db.rollback.assert_awaited_once()
        yield cleanup_db

    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch(
            "tracecat.agent.backends.base.get_async_session_context_manager",
            cleanup_session,
        ),
        patch.object(
            DefaultBackend, "_claim_unstarted_turn", AsyncMock(return_value=True)
        ) as claim,
        pytest.raises(RuntimeError) as caught,
    ):
        await DefaultBackend().start_turn(ctx)
    claim.assert_awaited_once_with(ctx.run_id, client)
    assert isinstance(caught.value, SessionDispatchUncertain) == (
        failure in {"execute", "commit", "ownership"}
    )
    assert caught.value.__context__ is None
    assert "private" not in str(caught.value)
    rpc.assert_not_awaited()
    ctx.db.commit.assert_awaited_once()
    if failure == "rollback":
        ctx.db.invalidate.assert_awaited_once()
    else:
        ctx.db.invalidate.assert_not_awaited()
    released = failure in {None, "rollback"}
    assert feed_events == (
        [(SessionFeedEventType.RUN_FINISHED, ctx.run_id, None)] if released else []
    )


@pytest.mark.anyio
async def test_rpc_error_after_successful_start_does_not_release_reservation():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    start_workflow = Client.start_workflow

    async def start_then_fail(client, *args, **kwargs):
        await start_workflow(client, *args, **kwargs)
        raise RPCError("post-dispatch failure", RPCStatusCode.INVALID_ARGUMENT, b"")

    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(Client, "start_workflow", start_then_fail),
        pytest.raises(SessionDispatchUncertain),
    ):
        await DefaultBackend().start_turn(ctx)
    rpc.assert_awaited_once()
    ctx.db.execute.assert_not_awaited()
    ctx.db.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_interceptor_cannot_retry_an_uncertain_start():
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    # A hidden second attempt would turn the ambiguous outcome into a rejection.
    rpc.side_effect = [
        RPCError("lost acknowledgement", RPCStatusCode.UNAVAILABLE, b""),
        RPCError("permissions changed", RPCStatusCode.PERMISSION_DENIED, b""),
    ]
    start_workflow = Client.start_workflow

    async def retry_start(client, *args, **kwargs):
        try:
            return await start_workflow(client, *args, **kwargs)
        except RPCError:
            return await start_workflow(client, *args, **kwargs)

    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch.object(Client, "start_workflow", retry_start),
        pytest.raises(SessionDispatchUncertain),
    ):
        await DefaultBackend().start_turn(ctx)
    rpc.assert_awaited_once()
    ctx.db.execute.assert_not_awaited()
    ctx.db.commit.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("private SDK details"),
        RPCError("private SDK details", RPCStatusCode.UNAVAILABLE, b""),
        RPCError("private SDK details", RPCStatusCode.DEADLINE_EXCEEDED, b""),
        RPCError("private SDK details", RPCStatusCode.ALREADY_EXISTS, b""),
        RPCError("private SDK details", RPCStatusCode.CANCELLED, b""),
        RPCError("private SDK details", RPCStatusCode.UNKNOWN, b""),
        RPCError("private SDK details", RPCStatusCode.RESOURCE_EXHAUSTED, b""),
        RPCError("private SDK details", RPCStatusCode.ABORTED, b""),
        RPCError("private SDK details", RPCStatusCode.INTERNAL, b""),
        RPCError("private SDK details", RPCStatusCode.DATA_LOSS, b""),
        WorkflowAlreadyStartedError("workflow-1", "test"),
        RuntimeError("unknown outcome"),
        TypeError("failure after dispatch"),
        ValueError("failure after dispatch"),
    ],
)
async def test_builtin_lost_ack_retains_ownership_without_raw_exception_context(error):
    ctx = context()
    assert isinstance(ctx.db, AsyncMock)
    client, rpc = temporal_client()
    rpc.side_effect = error
    with patch(
        "tracecat.agent.backends.base.get_temporal_client",
        return_value=client,
    ):
        with pytest.raises(SessionDispatchUncertain) as caught:
            await DefaultBackend().start_turn(ctx)
    assert caught.value.__context__ is None
    assert ctx.session.curr_run_id == ctx.run_id
    assert ctx.session.active_stream_id == ctx.stream_id
    ctx.db.execute.assert_not_awaited()
    ctx.db.commit.assert_awaited_once()
    ctx.db.rollback.assert_not_awaited()


@pytest.mark.anyio
async def test_missing_backend_history_raises_and_lifecycle_reports_unavailable():
    ctx = context()
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    result = Mock()
    result.scalars.return_value.all.return_value = []
    assert isinstance(ctx.db, AsyncMock)
    ctx.db.execute.return_value = result
    with patch.object(service, "get_session", return_value=ctx.session):
        with pytest.raises(TracecatServiceError, match="backend is not installed"):
            await service.list_messages(ctx.session.id)
        lifecycle = await service.get_turn_lifecycle(ctx.session)
        assert lifecycle.lifecycle == TurnLifecycle.UNAVAILABLE
        assert lifecycle.run_id == ctx.run_id
        with pytest.raises(TracecatValidationError, match="unavailable"):
            await service.validate_turn_request(
                ctx.session.id, BasicChatRequest(message="Hello")
            )
    ctx.db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("native_history", [False, True])
async def test_disabled_backend_keeps_saved_history_readable(native_history):
    ctx = context()
    service = AgentSessionService(ctx.db, ctx.role)
    provider = Mock(spec=DefaultBackend)
    provider.is_enabled.return_value = False
    saved_content = {
        "type": "user",
        "message": {"type": "user", "content": "Saved message"},
    }
    entry = AgentSessionHistory(
        id=uuid4(),
        workspace_id=ctx.role.workspace_id,
        session_id=ctx.session.id,
        kind="chat-message",
        content={"native_text": "Saved message"} if native_history else saved_content,
    )
    history = Mock(
        load=AsyncMock(return_value=[entry]),
        project=Mock(return_value=saved_content),
    )
    provider.history = history if native_history else None
    result = Mock()
    result.scalars.return_value.all.return_value = []
    assert isinstance(ctx.db, AsyncMock)
    ctx.db.execute.return_value = result
    with (
        patch.object(service, "get_session", return_value=ctx.session),
        patch.object(
            service, "_visible_history_entries", return_value=[entry]
        ) as load_shared_history,
        patch.object(
            registry, "get_agent_backends", return_value={"external": provider}
        ),
    ):
        assert not registry.agent_backend_available("external", "claude_code")
        messages = await service.list_messages(ctx.session.id)
        assert len(messages) == 1
        assert isinstance(messages[0].message, UserMessage)
        assert messages[0].message.content == "Saved message"
        with pytest.raises(TracecatValidationError, match="unavailable"):
            await service.validate_turn_request(
                ctx.session.id, BasicChatRequest(message="New message")
            )
    if native_history:
        history.load.assert_awaited_once()
        history.project.assert_called_once_with(entry)
        load_shared_history.assert_not_awaited()
    else:
        load_shared_history.assert_awaited_once()
        history.load.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "backend_id,harness", [("ee", "claude_code"), ("oss", "other_harness")]
)
async def test_durable_activity_rejects_existing_session_with_different_identity(
    backend_id, harness
):
    ctx = context()
    ctx.session.backend_id = backend_id
    ctx.session.harness_type = harness
    service = AsyncMock()
    service.get_session.return_value = ctx.session
    manager = AsyncMock()
    manager.__aenter__.return_value = service
    with patch.object(AgentSessionService, "with_session", return_value=manager):
        with pytest.raises(ApplicationError):
            await create_session_activity(
                CreateSessionInput(
                    role=ctx.role,
                    session_id=ctx.session.id,
                    require_existing=True,
                    entity_type=AgentSessionEntity.WORKSPACE_CHAT,
                    entity_id=uuid4(),
                    curr_run_id=uuid4(),
                )
            )
    service.session.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,expected",
    [
        (WorkflowExecutionStatus.RUNNING, TurnLifecycle.RUNNING),
        (WorkflowExecutionStatus.CONTINUED_AS_NEW, TurnLifecycle.RUNNING),
        (WorkflowExecutionStatus.COMPLETED, TurnLifecycle.COMPLETED),
        (WorkflowExecutionStatus.CANCELED, TurnLifecycle.CANCELLED),
        (WorkflowExecutionStatus.FAILED, TurnLifecycle.FAILED),
        (WorkflowExecutionStatus.TERMINATED, TurnLifecycle.FAILED),
        (WorkflowExecutionStatus.TIMED_OUT, TurnLifecycle.FAILED),
    ],
)
async def test_backend_maps_execution_lifecycle(status, expected):
    run_id = uuid4()
    handle = Mock(describe=AsyncMock(return_value=SimpleNamespace(status=status)))
    client = Mock(get_workflow_handle_for=Mock(return_value=handle))
    with patch("tracecat.agent.backends.base.get_temporal_client", return_value=client):
        assert await DefaultBackend().get_turn_lifecycle(run_id) == expected
    client.get_workflow_handle_for.assert_called_once_with(
        DurableAgentWorkflow.run, f"agent/{run_id}"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method", ["get_turn_lifecycle", "get_turn_lifecycle_for_control"]
)
async def test_backend_missing_execution_is_terminal(method: str):
    handle = Mock(
        describe=AsyncMock(side_effect=RPCError("gone", RPCStatusCode.NOT_FOUND, b""))
    )
    client = Mock(get_workflow_handle_for=Mock(return_value=handle))
    with patch("tracecat.agent.backends.base.get_temporal_client", return_value=client):
        assert await getattr(DefaultBackend(), method)(uuid4()) == TurnLifecycle.FAILED


@pytest.mark.anyio
@pytest.mark.parametrize(
    "code",
    [
        RPCStatusCode.UNAVAILABLE,
        RPCStatusCode.DEADLINE_EXCEEDED,
        RPCStatusCode.RESOURCE_EXHAUSTED,
        RPCStatusCode.CANCELLED,
    ],
)
async def test_control_lookup_outage_is_uncertain_not_finished(code):
    handle = Mock(describe=AsyncMock(side_effect=RPCError("down", code, b"")))
    client = Mock(get_workflow_handle_for=Mock(return_value=handle))
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        pytest.raises(AgentControlUncertain),
    ):
        await DefaultBackend().get_turn_lifecycle_for_control(uuid4())


@pytest.mark.anyio
async def test_stop_during_temporal_outage_is_uncertain():
    ctx = context()
    ctx.session.curr_run_id = ctx.run_id
    service = AgentSessionService(ctx.db, ctx.role)
    provider = _control_provider()
    provider.get_turn_lifecycle_for_control = AsyncMock(
        side_effect=AgentControlUncertain("Temporal is unavailable")
    )
    with (
        patch.object(service, "_controlled_session", return_value=ctx.session),
        patch(
            "tracecat.agent.session.service.find_agent_backend", return_value=provider
        ),
        pytest.raises(AgentControlUncertain),
    ):
        await service.stop_run(ctx.session.id, run_id=ctx.run_id)
    provider.cancel.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure,expected",
    [
        (WorkflowUpdateRPCTimeoutOrCancelledError(), AgentControlUncertain),
        (ValueError("private result decoding details"), AgentControlUncertain),
        (TimeoutError("private transport timeout"), AgentControlUncertain),
        (
            RPCError("private transport details", RPCStatusCode.UNAVAILABLE, b""),
            AgentControlUncertain,
        ),
        (
            WorkflowUpdateFailedError(ApplicationError("private rejection")),
            AgentControlRejected,
        ),
    ],
)
async def test_backend_approval_errors_preserve_outcome_without_sdk_context(
    failure, expected
):
    submission = WorkflowApprovalSubmission(approvals={}, new_stream_id=uuid4())
    handle = Mock(execute_update=AsyncMock(side_effect=failure))
    client = Mock(get_workflow_handle_for=Mock(return_value=handle))
    with patch("tracecat.agent.backends.base.get_temporal_client", return_value=client):
        with pytest.raises(expected) as caught:
            await DefaultBackend().submit_approvals(uuid4(), submission)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["connect", "handle"])
async def test_pre_submission_failure_is_definitive(stage: str):
    submission = WorkflowApprovalSubmission(approvals={}, new_stream_id=uuid4())
    get_client = (
        AsyncMock(
            side_effect=RPCError(
                "connection unavailable", RPCStatusCode.UNAVAILABLE, b""
            )
        )
        if stage == "connect"
        else AsyncMock(
            return_value=Mock(
                get_workflow_handle_for=Mock(side_effect=ValueError("invalid workflow"))
            )
        )
    )
    with patch("tracecat.agent.backends.base.get_temporal_client", new=get_client):
        with pytest.raises(AgentControlRejected) as caught:
            await DefaultBackend().submit_approvals(uuid4(), submission)
    assert caught.value.__context__ is None


@pytest.mark.anyio
async def test_default_cancel_keeps_workflow_control_when_executor_signal_fails():
    run_id = uuid4()
    handle = Mock(execute_update=AsyncMock())
    client = Mock(get_workflow_handle_for=Mock(return_value=handle))
    with (
        patch("tracecat.agent.backends.base.get_temporal_client", return_value=client),
        patch(
            "tracecat.agent.backends.base.signal_turn_cancel",
            side_effect=RuntimeError,
        ),
    ):
        await DefaultBackend().cancel(run_id)
    client.get_workflow_handle_for.assert_called_once_with(
        DurableAgentWorkflow.run, f"agent/{run_id}"
    )
    assert (
        handle.execute_update.await_args.args[0] is DurableAgentWorkflow.request_cancel
    )


@pytest.mark.anyio
async def test_default_backend_caps_sessions_at_agent_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.types.TRACECAT__AGENT_SANDBOX_TIMEOUT",
        21600,
    )
    workspace_id = uuid4()
    sender = uuid4()
    args = await DefaultBackend().build_workflow_args(
        SessionWorkflowContext(
            session_id=uuid4(),
            backend_id="default",
            harness_type=None,
            title="Chat",
            entity_type=AgentSessionEntity.WORKSPACE_CHAT,
            entity_id=workspace_id,
            tools=None,
            agent_preset_id=None,
            agent_preset_version_id=None,
            role=Role(
                type="user",
                workspace_id=workspace_id,
                organization_id=uuid4(),
                user_id=uuid4(),
                service_id="tracecat-api",
            ),
            config=AgentConfig(
                model_name="claude-sonnet-4-5", model_provider="anthropic"
            ),
            prompt="hello",
            run_id=uuid4(),
            stream_id=uuid4(),
            from_session_id=sender,
        )
    )

    assert args.agent_args.timeout_seconds == AGENT_TIMEOUT_SECONDS_DEFAULT
    # A peer's prompt keeps its sender, so the executor writes it with no author.
    assert args.agent_args.from_session_id == sender
    assert args.trigger_chain == []


@pytest.mark.anyio
async def test_default_backend_build_workflow_args_forwards_trigger_chain_only_for_trigger_turns() -> (
    None
):
    workspace_id = uuid4()
    trigger_id = uuid4()
    session_id = uuid4()
    session = SimpleNamespace(
        id=session_id,
        backend_id="default",
        harness_type=None,
        title="Trigger run",
        entity_type=AgentSessionEntity.AGENT_PRESET.value,
        entity_id=uuid4(),
        tools=None,
        agent_preset_id=uuid4(),
        agent_preset_version_id=None,
        # Even when a session row was created by a trigger, a later human chat
        # turn must not inherit the session's trigger_chain onto workflow args.
        trigger_chain=[trigger_id],
    )
    role = Role(
        type="service",
        workspace_id=workspace_id,
        organization_id=uuid4(),
        user_id=None,
        service_id="tracecat-triggers",
    )
    cfg = AgentConfig(model_name="claude-sonnet-4-5", model_provider="anthropic")

    trigger_args = await DefaultBackend().build_workflow_args(
        workflow_context(
            SessionTurnContext(
                db=Mock(),
                session=session,  # ty: ignore[invalid-argument-type]
                role=role,
                config=cfg,
                prompt="alert payload",
                run_id=uuid4(),
                stream_id=uuid4(),
                trigger_id=trigger_id,
                trigger_chain=(trigger_id,),
            )
        )
    )
    assert trigger_args.trigger_chain == [trigger_id]

    chat_args = await DefaultBackend().build_workflow_args(
        workflow_context(
            SessionTurnContext(
                db=Mock(),
                session=session,  # ty: ignore[invalid-argument-type]
                role=role,
                config=cfg,
                prompt="human follow-up",
                run_id=uuid4(),
                stream_id=uuid4(),
            )
        )
    )
    assert chat_args.trigger_chain == []


@pytest.mark.anyio
async def test_trigger_start_populates_trigger_chain_on_workflow_args() -> None:
    from tracecat.triggers.start import AgentTarget, start_agent_target

    ctx = context()
    trigger_id = uuid4()
    upstream_trigger_id = uuid4()
    chain = [upstream_trigger_id, trigger_id]
    preset_id = uuid4()
    ctx.session.created_by = None
    ctx.session.entity_type = AgentSessionEntity.AGENT_PRESET.value
    ctx.session.entity_id = preset_id
    ctx.session.agent_preset_id = preset_id
    ctx.session.curr_run_id = None
    ctx.session.backend_id = "default"
    ctx.session.harness_type = None

    service = AgentSessionService(ctx.db, ctx.role)
    backend = DefaultBackend()
    built_args: list[AgentWorkflowArgs] = []

    async def capture_start_turn(turn_ctx: SessionTurnContext) -> None:
        built_args.append(await backend.build_workflow_args(workflow_context(turn_ctx)))

    @contextlib.asynccontextmanager
    async def fake_agent_config(_session: object):
        yield ctx.config

    admission = SimpleNamespace(raise_if_refused=lambda: None)
    target = AgentTarget(
        binding_id=uuid4(),
        trigger_id=trigger_id,
        trigger_name="Alert trigger",
        agent_preset_id=preset_id,
        instruction="Triage the alert",
    )

    with (
        patch.object(
            service,
            "get_or_create_session",
            AsyncMock(return_value=(ctx.session, True)),
        ),
        patch.object(
            service,
            "_load_message_session",
            AsyncMock(return_value=(ctx.session, backend, admission)),
        ),
        patch.object(service, "_message_run", AsyncMock(return_value=ctx.run_id)),
        patch.object(
            service, "is_first_prompt_for_session", AsyncMock(return_value=False)
        ),
        patch.object(service, "_page_context_prompt", AsyncMock(return_value=None)),
        patch.object(service, "_build_agent_config", fake_agent_config),
        patch(
            "tracecat.agent.session.service.artifact_mention_prompt",
            AsyncMock(return_value=None),
        ),
        patch(
            "tracecat.agent.session.service.get_agent_backend",
            return_value=backend,
        ),
        patch.object(backend, "start_turn", AsyncMock(side_effect=capture_start_turn)),
    ):
        outcome = await start_agent_target(
            service,
            target=target,
            occurrence_key="occ-1",
            message="alert payload",
            trigger_chain=chain,
        )

    assert outcome == "started"
    assert len(built_args) == 1
    assert built_args[0].trigger_chain == chain
    assert built_args[0].source_wf_exec_id is None
