"""Unit tests for PR 4 (ENG-2878): activity:platform_retry policy and prep mode helpers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.exceptions import ApplicationError
from tracecat_ee.agent.workflows.durable import (
    _DIRECT_CHAT_PREP_DEADLINE,
    AgentWorkflowArgs,
    DurableAgentWorkflow,
    _CancelledBeforeDispatch,
    _PrepRetryMode,
)

from tracecat.agent.preset.activities import (
    PrepareAgentRunActivityInput,
    PrepareAgentRunResult,
    prepare_agent_run_activity,
)
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.activities import LoadSessionInput, LoadSessionResult
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.dsl.common import RETRY_POLICIES
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.temporal.errors import extract_error_classification


def _make_role() -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


def _make_args(
    *,
    source_wf_exec_id: str | None = None,
    trigger_chain: list[uuid.UUID] | None = None,
) -> AgentWorkflowArgs:
    return AgentWorkflowArgs(
        role=_make_role(),
        agent_args=RunAgentArgs(
            session_id=uuid.uuid4(),
            user_prompt="hello",
            config=AgentConfig(
                model_name="claude-3-5-sonnet-20241022",
                model_provider="anthropic",
            ),
        ),
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=uuid.uuid4(),
        source_wf_exec_id=source_wf_exec_id,
        trigger_chain=trigger_chain or [],
    )


def test_platform_retry_policy_is_uncapped_with_expected_backoff_and_no_type_denylist() -> (
    None
):
    policy = RETRY_POLICIES["activity:platform_retry"]
    assert policy.initial_interval == timedelta(seconds=1)
    assert policy.maximum_interval == timedelta(seconds=30)
    assert policy.maximum_attempts == 0
    assert policy.non_retryable_error_types is None


def test_initialize_prep_mode_selects_uncapped_for_dsl_child() -> None:
    args = _make_args(source_wf_exec_id="wfe-123")
    wf = DurableAgentWorkflow(args)
    wf._initialize_prep_mode(args)

    assert wf._prep_mode is _PrepRetryMode.UNCAPPED
    assert wf._prep_deadline is None


def test_initialize_prep_mode_selects_uncapped_for_trigger_started_run() -> None:
    args = _make_args(source_wf_exec_id=None, trigger_chain=[uuid.uuid4()])
    wf = DurableAgentWorkflow(args)

    with patch(
        "tracecat_ee.agent.workflows.durable.workflow.info",
        return_value=SimpleNamespace(parent=None),
    ):
        wf._initialize_prep_mode(args)

    assert wf._prep_mode is _PrepRetryMode.UNCAPPED
    assert wf._prep_deadline is None


def test_initialize_prep_mode_selects_direct_chat_with_two_minute_deadline() -> None:
    args = _make_args(source_wf_exec_id=None)
    wf = DurableAgentWorkflow(args)
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.info",
            return_value=SimpleNamespace(parent=None),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=now,
        ),
    ):
        wf._initialize_prep_mode(args)

    assert wf._prep_mode is _PrepRetryMode.DIRECT_CHAT
    assert wf._prep_deadline == now + _DIRECT_CHAT_PREP_DEADLINE


def test_initialize_prep_mode_selects_bounded_for_case_comment_child() -> None:
    args = _make_args(source_wf_exec_id=None)
    wf = DurableAgentWorkflow(args)

    with patch(
        "tracecat_ee.agent.workflows.durable.workflow.info",
        return_value=SimpleNamespace(parent=SimpleNamespace(workflow_id="case-parent")),
    ):
        wf._initialize_prep_mode(args)

    assert wf._prep_mode is _PrepRetryMode.BOUNDED
    assert wf._prep_deadline is None


@pytest.mark.anyio
async def test_execute_prep_uncapped_uses_platform_retry_without_schedule_to_close_timeout() -> (
    None
):
    args = _make_args(source_wf_exec_id="wfe-123")
    wf = DurableAgentWorkflow(args)
    wf._initialize_prep_mode(args)
    expected = PrepareAgentRunResult(
        config=AgentConfigPayload(
            model_name="claude-3-5-sonnet-20241022",
            model_provider="anthropic",
            retries=3,
        ),
        session=LoadSessionResult(found=False),
    )

    class _DoneHandle:
        def done(self) -> bool:
            return True

        def cancel(self) -> bool:
            raise AssertionError("done handle must not be cancelled")

        def __await__(self):
            async def _coro() -> PrepareAgentRunResult:
                return expected

            return _coro().__await__()

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity",
            return_value=_DoneHandle(),
        ) as start_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.wait_condition",
            AsyncMock(return_value=None),
        ),
    ):
        result = await wf._execute_prep(
            prepare_agent_run_activity,
            PrepareAgentRunActivityInput(
                role=args.role,
                source=expected.config,
                session_id=args.agent_args.session_id,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
        )

    assert result is expected
    start_mock.assert_called_once()
    kwargs = start_mock.call_args.kwargs
    assert kwargs["retry_policy"] == RETRY_POLICIES["activity:platform_retry"]
    assert kwargs["schedule_to_close_timeout"] is None


@pytest.mark.anyio
async def test_execute_prep_uncapped_unpatched_falls_back_to_execute_activity() -> None:
    args = _make_args(source_wf_exec_id="wfe-123")
    wf = DurableAgentWorkflow(args)
    wf._initialize_prep_mode(args)
    expected = PrepareAgentRunResult(
        config=AgentConfigPayload(
            model_name="claude-3-5-sonnet-20241022",
            model_provider="anthropic",
            retries=3,
        ),
        session=LoadSessionResult(found=False),
    )

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=False
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.execute_activity",
            AsyncMock(return_value=expected),
        ) as exec_mock,
    ):
        result = await wf._execute_prep(
            prepare_agent_run_activity,
            PrepareAgentRunActivityInput(
                role=args.role,
                source=expected.config,
                session_id=args.agent_args.session_id,
            ),
            start_to_close_timeout=timedelta(seconds=30),
            bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
        )

    assert result is expected
    exec_mock.assert_awaited_once()
    kwargs = exec_mock.call_args.kwargs
    assert kwargs["retry_policy"] == RETRY_POLICIES["activity:platform_retry"]
    assert "schedule_to_close_timeout" not in kwargs


@pytest.mark.anyio
async def test_execute_prep_uncapped_cancels_before_start_if_cancel_already_requested() -> (
    None
):
    args = _make_args(source_wf_exec_id=None, trigger_chain=[uuid.uuid4()])
    wf = DurableAgentWorkflow(args)
    wf._prep_mode = _PrepRetryMode.UNCAPPED
    wf._cancel_requested = True

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity",
            MagicMock(side_effect=AssertionError("must not start after cancel")),
        ) as start_mock,
    ):
        with pytest.raises(_CancelledBeforeDispatch):
            await wf._execute_prep(
                prepare_agent_run_activity,
                PrepareAgentRunActivityInput(
                    role=args.role,
                    source=AgentConfigPayload(
                        model_name="claude-3-5-sonnet-20241022",
                        model_provider="anthropic",
                        retries=3,
                    ),
                    session_id=args.agent_args.session_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
            )

    start_mock.assert_not_called()


@pytest.mark.anyio
async def test_execute_prep_direct_chat_short_circuits_when_deadline_elapsed() -> None:
    args = _make_args(source_wf_exec_id=None)
    wf = DurableAgentWorkflow(args)
    started_at = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    wf._prep_mode = _PrepRetryMode.DIRECT_CHAT
    wf._prep_deadline = started_at + _DIRECT_CHAT_PREP_DEADLINE

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=started_at + timedelta(minutes=2, seconds=1),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity",
            MagicMock(side_effect=AssertionError("must not start after deadline")),
        ) as start_mock,
    ):
        with pytest.raises(ApplicationError) as exc_info:
            await wf._execute_prep(
                prepare_agent_run_activity,
                PrepareAgentRunActivityInput(
                    role=args.role,
                    source=AgentConfigPayload(
                        model_name="claude-3-5-sonnet-20241022",
                        model_provider="anthropic",
                        retries=3,
                    ),
                    session_id=args.agent_args.session_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
            )

    start_mock.assert_not_called()
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is RuntimeErrorKind.AGENT_PREPARATION_FAILED
    assert classification.retry_disposition is RetryDisposition.RETRYABLE


@pytest.mark.anyio
async def test_execute_prep_direct_chat_fresh_timeout_ignores_expired_initial_deadline() -> (
    None
):
    args = _make_args(source_wf_exec_id=None)
    wf = DurableAgentWorkflow(args)
    started_at = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    wf._prep_mode = _PrepRetryMode.DIRECT_CHAT
    wf._prep_deadline = started_at + _DIRECT_CHAT_PREP_DEADLINE

    expected = LoadSessionResult(found=True, sdk_session_id="sdk-1")

    class _DoneHandle:
        def done(self) -> bool:
            return True

        def cancel(self) -> bool:
            raise AssertionError("done handle must not be cancelled")

        def __await__(self):
            async def _coro() -> LoadSessionResult:
                return expected

            return _coro().__await__()

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.now",
            return_value=started_at + timedelta(minutes=15),
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity",
            return_value=_DoneHandle(),
        ) as start_mock,
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.wait_condition",
            AsyncMock(return_value=None),
        ),
    ):
        result = await wf._execute_prep(
            AsyncMock(),
            LoadSessionInput(role=args.role, session_id=args.agent_args.session_id),
            start_to_close_timeout=timedelta(seconds=30),
            bounded_retry_policy=RETRY_POLICIES["activity:retry_idempotent"],
            fresh_timeout=_DIRECT_CHAT_PREP_DEADLINE,
        )

    assert result is expected
    kwargs = start_mock.call_args.kwargs
    assert kwargs["schedule_to_close_timeout"] == _DIRECT_CHAT_PREP_DEADLINE
    assert kwargs["retry_policy"] == RETRY_POLICIES["activity:platform_retry"]


@pytest.mark.anyio
async def test_execute_prep_direct_chat_cancels_before_start_if_cancel_already_requested() -> (
    None
):
    args = _make_args(source_wf_exec_id=None)
    wf = DurableAgentWorkflow(args)
    wf._prep_mode = _PrepRetryMode.DIRECT_CHAT
    wf._prep_deadline = datetime(2026, 12, 9, 12, 2, tzinfo=UTC)
    wf._cancel_requested = True

    with (
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.patched", return_value=True
        ),
        patch(
            "tracecat_ee.agent.workflows.durable.workflow.start_activity",
            MagicMock(side_effect=AssertionError("must not start after cancel")),
        ) as start_mock,
    ):
        with pytest.raises(_CancelledBeforeDispatch):
            await wf._execute_prep(
                prepare_agent_run_activity,
                PrepareAgentRunActivityInput(
                    role=args.role,
                    source=AgentConfigPayload(
                        model_name="claude-3-5-sonnet-20241022",
                        model_provider="anthropic",
                        retries=3,
                    ),
                    session_id=args.agent_args.session_id,
                ),
                start_to_close_timeout=timedelta(seconds=30),
                bounded_retry_policy=RETRY_POLICIES["activity:retry_rollout"],
            )

    start_mock.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "token_uri",
    [
        "https://oauth2.googleapis.com:invalid/token",
        "https://oauth2.googleapis.com:99999/token",
        "https://[::1/token",
        "https://attacker.example\\foo.googleapis.com/token",
    ],
    ids=[
        "bad-port",
        "out-of-range-port",
        "unmatched-brackets",
        "backslash-differential",
    ],
)
async def test_prepare_agent_run_activity_classifies_malformed_vertex_token_uri_non_retryable(
    token_uri: str,
) -> None:
    import orjson

    from tracecat.agent.gateway_credentials import _refresh_vertex_token
    from tracecat.agent.preset.activities import AgentPresetRef

    blob = orjson.dumps({"type": "service_account", "token_uri": token_uri}).decode()

    class _AsyncContext:
        def __init__(self, value: object) -> None:
            self._value = value

        async def __aenter__(self) -> object:
            return self._value

        async def __aexit__(self, *_args: object) -> None:
            return None

    async def _trigger_vertex_refresh(*_args: object, **_kwargs: object) -> object:
        _refresh_vertex_token(blob)
        raise AssertionError("expected _refresh_vertex_token to fail")

    preset_service = SimpleNamespace(
        session=object(),
        resolve_agent_preset_config=_trigger_vertex_refresh,
    )

    with (
        patch(
            "tracecat.agent.preset.activities.AgentPresetService.with_session",
            return_value=_AsyncContext(preset_service),
        ),
        pytest.raises(ApplicationError) as exc_info,
    ):
        await prepare_agent_run_activity(
            PrepareAgentRunActivityInput(
                role=_make_role(),
                source=AgentPresetRef(preset_slug="vertex-agent"),
                session_id=uuid.uuid4(),
            )
        )

    assert exc_info.value.non_retryable is True
    assert token_uri not in str(exc_info.value)
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert classification.cause_type == "TracecatValidationError"
