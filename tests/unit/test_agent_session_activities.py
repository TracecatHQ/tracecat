from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from tracecat.agent import channel_notifier
from tracecat.agent.channel_notifier import TurnFinished
from tracecat.agent.session.activities import (
    FinalizeTurnInput,
    LoadSessionInput,
    LoadSessionResult,
    PendingToolResult,
    ReconcileToolResultsInput,
    finalize_turn_activity,
    load_session_activity,
    reconcile_tool_results_activity,
)
from tracecat.auth.types import Role
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage.object import ExternalObject, ObjectRef
from tracecat.temporal.errors import (
    extract_error_capture,
    extract_error_classification,
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "emit_terminal_done",
    [False, True],
    ids=["legacy-workflow", "combined-workflow"],
)
async def test_finalize_turn_activity_bridges_workflow_versions(
    monkeypatch: pytest.MonkeyPatch,
    *,
    emit_terminal_done: bool,
) -> None:
    service = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
    )
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    active_stream_id = uuid.uuid4()
    input = FinalizeTurnInput(
        role=role,
        session_id=session_id,
        run_id=run_id,
        active_stream_id=active_stream_id,
        emit_terminal_done=emit_terminal_done,
    )

    result = await finalize_turn_activity(input)

    if emit_terminal_done:
        assert result is not None
        assert result.terminal_done_emitted is True
        service.finalize_turn.assert_awaited_once_with(
            session_id,
            run_id,
            active_stream_id=active_stream_id,
            claim_run_id=None,
        )
        service.clear_turn_pointers.assert_not_awaited()
    else:
        assert result is None
        service.clear_turn_pointers.assert_awaited_once_with(
            session_id,
            run_id,
            claim_run_id=None,
        )
        service.finalize_turn.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("emit_terminal_done", [False, True])
@pytest.mark.parametrize("claim_run_id", [None, "wf-claim-recorded-1"])
async def test_finalize_turn_activity_forwards_claim_run_id_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
    *,
    emit_terminal_done: bool,
    claim_run_id: str | None,
) -> None:
    """finalize_turn_activity forwards input.claim_run_id as-is without falling back
    to activity.info().workflow_run_id (which would strand pre-patch turns during
    mixed-version rollouts)."""
    service = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )
    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
    )
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    active_stream_id = uuid.uuid4()
    env = ActivityEnvironment()

    await env.run(
        finalize_turn_activity,
        FinalizeTurnInput(
            role=role,
            session_id=session_id,
            run_id=run_id,
            active_stream_id=active_stream_id,
            emit_terminal_done=emit_terminal_done,
            claim_run_id=claim_run_id,
        ),
    )

    if emit_terminal_done:
        service.finalize_turn.assert_awaited_once_with(
            session_id,
            run_id,
            active_stream_id=active_stream_id,
            claim_run_id=claim_run_id,
        )
    else:
        service.clear_turn_pointers.assert_awaited_once_with(
            session_id,
            run_id,
            claim_run_id=claim_run_id,
        )


@pytest.mark.anyio
async def test_finalize_turn_pushes_before_the_release_even_when_pushing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    service = AsyncMock()
    service.finalize_turn.side_effect = lambda *_, **__: order.append("release")
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    class _DownNotifier:
        async def push(self, role: Role, update: TurnFinished) -> str | None:
            del role, update
            order.append("push")
            raise ApplicationError("channel gone", non_retryable=True)

    monkeypatch.setattr(
        channel_notifier, "get_channel_notifier", lambda: _DownNotifier()
    )
    session_id, run_id = uuid.uuid4(), uuid.uuid4()
    role = Role(
        type="service", workspace_id=uuid.uuid4(), service_id="tracecat-service"
    )

    result = await finalize_turn_activity(
        FinalizeTurnInput(
            role=role,
            session_id=session_id,
            run_id=run_id,
            emit_terminal_done=True,
            channel_updates=[TurnFinished(session_id=session_id, run_id=run_id)],
        )
    )

    assert order == ["push", "release"]
    assert result is not None and result.terminal_done_emitted is True


@pytest.mark.anyio
async def test_reconcile_tool_results_raises_on_materialization_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = MagicMock()
    stream.append = AsyncMock()

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        AsyncMock(return_value=stream),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.retrieve_stored_object",
        AsyncMock(side_effect=RuntimeError("blob unavailable")),
    )

    input = ReconcileToolResultsInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        role=Role(
            type="service",
            user_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            service_id="tracecat-service",
        ),
        pending_results=[
            PendingToolResult(
                tool_call_id="toolu_123",
                tool_name="core.http_request",
                stored_result=ExternalObject(
                    ref=ObjectRef(
                        bucket="tracecat-workflow",
                        key="results/test",
                        size_bytes=1,
                        sha256="0" * 64,
                    )
                ),
            )
        ],
    )

    with pytest.raises(RuntimeError, match="blob unavailable"):
        await reconcile_tool_results_activity(input)

    stream.append.assert_not_awaited()


@pytest.mark.anyio
async def test_reconcile_tool_results_removes_interrupts_and_returns_tool_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = MagicMock()
    stream.append = AsyncMock()

    service = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        AsyncMock(return_value=stream),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    input = ReconcileToolResultsInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        role=Role(
            type="service",
            user_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            service_id="tracecat-service",
        ),
        pending_results=[
            PendingToolResult(
                tool_call_id="toolu_123",
                tool_name="core.http_request",
                raw_result={"status": "ok"},
            )
        ],
    )

    result = await reconcile_tool_results_activity(input)

    assert len(result.results) == 1
    assert result.results[0].tool_call_id == "toolu_123"
    assert result.results[0].result == {"status": "ok"}
    stream.append.assert_awaited_once()
    service.replace_interrupt_with_tool_results.assert_awaited_once_with(
        input.session_id,
        result.results,
    )


@pytest.mark.anyio
async def test_reconcile_tool_results_appends_artifact_side_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = MagicMock()
    stream.append = AsyncMock()

    service = AsyncMock()
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service

    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentStream.new",
        AsyncMock(return_value=stream),
    )
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    input = ReconcileToolResultsInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        role=Role(
            type="service",
            user_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            service_id="tracecat-service",
        ),
        pending_results=[
            PendingToolResult(
                tool_call_id="toolu_123",
                tool_name="core.cases.create_case",
                tool_input={"summary": "Suspicious login"},
                raw_result={
                    "id": "case_123",
                    "summary": "Suspicious login",
                    "severity": "high",
                    "status": "new",
                },
            )
        ],
    )

    await reconcile_tool_results_activity(input)

    append_calls = [call.args[0] for call in stream.append.await_args_list]
    assert len(append_calls) == 2
    assert append_calls[0].tool_call_id == "toolu_123"
    assert append_calls[1].artifact_data is not None
    assert append_calls[1].artifact_data.op == "upsert"
    assert append_calls[1].artifact_data.artifact == {
        "type": "case",
        "id": "case_123",
        "title": "Suspicious login",
        "scope": {"parentToolCallId": "toolu_123"},
        "severity": "high",
        "status": "new",
    }
    service.apply_artifact_side_effects.assert_awaited_once()
    apply_args = service.apply_artifact_side_effects.await_args.args
    assert apply_args[0] == input.session_id
    assert len(apply_args[1]) == 1
    assert apply_args[1][0].op == "upsert"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "db_error",
    [
        ProgrammingError(
            "SELECT * FROM agent_session",
            {},
            Exception("column agent_session.missing does not exist"),
        ),
        OperationalError(
            "SELECT * FROM agent_session",
            {},
            Exception("connection refused"),
        ),
    ],
    ids=["programming-error", "operational-error"],
)
async def test_load_session_activity_raises_retryable_platform_error_on_db_failure(
    monkeypatch: pytest.MonkeyPatch,
    db_error: Exception,
) -> None:
    service = AsyncMock()
    service.get_session.side_effect = db_error
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
    )

    with pytest.raises(ApplicationError) as exc_info:
        await load_session_activity(
            LoadSessionInput(role=role, session_id=uuid.uuid4())
        )

    assert exc_info.value.non_retryable is False
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert classification.cause_type == type(db_error).__name__
    assert "agent_session" not in str(exc_info.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        TracecatAuthorizationError("Workspace access denied"),
        TracecatNotFoundError("Session workspace not found"),
        TracecatValidationError("Invalid session query"),
    ],
    ids=["authorization", "not-found", "validation"],
)
async def test_load_session_activity_classifies_typed_user_errors_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    service = AsyncMock()
    service.get_session.side_effect = error
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
    )

    with pytest.raises(ApplicationError) as exc_info:
        await load_session_activity(
            LoadSessionInput(role=role, session_id=uuid.uuid4())
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == type(error).__name__


@pytest.mark.anyio
async def test_load_session_activity_classifies_corrupt_binding_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AsyncMock()
    service.get_session.return_value = MagicMock(
        sdk_session_id=None,
        forked_from_session_id=None,
        forked_from_sdk_session_id=None,
        agents_binding={"subagents": "not-a-list"},
    )
    ctx = AsyncMock()
    ctx.__aenter__.return_value = service
    monkeypatch.setattr(
        "tracecat.agent.session.activities.AgentSessionService.with_session",
        MagicMock(return_value=ctx),
    )

    role = Role(
        type="service",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
    )

    event_id = "c" * 32
    captured: list[tuple[BaseException, object]] = []

    def _fake_capture(err: BaseException, classification, **_kwargs):
        captured.append((err, classification))
        return PlatformErrorCapture.for_error(event_id, classification)

    with (
        patch(
            "tracecat.temporal.errors.capture_activity_failure",
            side_effect=_fake_capture,
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await load_session_activity(
            LoadSessionInput(role=role, session_id=uuid.uuid4())
        )

    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "ValidationError"
    assert len(captured) == 1
    capture_detail = extract_error_capture(exc_info.value, classification)
    assert capture_detail is not None
    assert capture_detail.event_id == event_id


def test_load_session_result_keeps_legacy_error_field_for_replay() -> None:
    result = LoadSessionResult.model_validate({"found": False, "error": "old error"})
    assert result.found is False
    assert result.error == "old error"
