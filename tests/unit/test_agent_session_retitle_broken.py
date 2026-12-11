"""Unit tests for bulk broken-title regeneration service, workflow, and status helpers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import ActivityError
from temporalio.service import RPCError, RPCStatusCode

from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.agent.channels.messages import (
    ChannelMessage,
    ChannelMessageSender,
    QuotedMessage,
    QuotedMessageKind,
)
from tracecat.agent.llm import LLMCompletionError
from tracecat.agent.session.retitle_workflow import (
    BrokenSessionCandidate,
    RetitleBrokenSessionsInput,
    RetitleBrokenSessionsProgress,
    RetitleBrokenSessionsWorkflow,
    RetitleSingleSessionResult,
    get_retitle_job_status,
    retitle_workflow_id,
    start_retitle_job,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role


def _make_role(*, scopes: frozenset[str] | None = None) -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        scopes=(
            frozenset({"workspace:update", "agent:execute", "agent:read"})
            if scopes is None
            else scopes
        ),
    )


def _make_service(role: Role | None = None) -> tuple[AgentSessionService, AsyncMock]:
    db_session = AsyncMock()
    db_session.commit = AsyncMock()
    svc = AgentSessionService(db_session, role or _make_role())
    return svc, db_session


def _make_session(
    *,
    session_id: uuid.UUID,
    title: str,
    created_by: uuid.UUID | None,
    entity_type: str = AgentSessionEntity.WORKSPACE_CHAT.value,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=session_id,
        title=title,
        created_by=created_by,
        entity_type=entity_type,
    )


@pytest.mark.anyio
async def test_retitle_broken_session_renames_when_title_matches() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()
    update_result = MagicMock()
    update_result.scalar_one_or_none.return_value = session_id
    db_session.execute = AsyncMock(return_value=update_result)

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 3", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(
                return_value="Investigate suspicious Okta logins from unknown IP"
            ),
        ),
        patch(
            "tracecat.agent.session.service.generate_session_title",
            AsyncMock(return_value="Suspicious Okta Login Investigation"),
        ),
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 3")

    assert outcome == "renamed"
    db_session.execute.assert_awaited_once()
    db_session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_retitle_broken_session_renames_teammates_session_for_admin() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()
    update_result = MagicMock()
    update_result.scalar_one_or_none.return_value = session_id
    db_session.execute = AsyncMock(return_value=update_result)

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 3", created_by=uuid.uuid4()
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Investigate anomalous S3 bucket policy changes"),
        ),
        patch(
            "tracecat.agent.session.service.generate_session_title",
            AsyncMock(return_value="Anomalous S3 Policy Investigation"),
        ),
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 3")

    assert outcome == "renamed"
    db_session.execute.assert_awaited_once()
    db_session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_settings_only_credentials() -> None:
    role = _make_role(scopes=frozenset({"workspace:update"}))
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 3", created_by=uuid.uuid4()
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Should not be called"),
        ) as extract_mock,
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 3")

    assert outcome == "skipped"
    extract_mock.assert_not_awaited()
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_when_caller_not_admin() -> None:
    role = _make_role(scopes=frozenset({"agent:execute", "agent:read"}))
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 3", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Should not be called"),
        ) as extract_mock,
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 3")

    assert outcome == "skipped"
    extract_mock.assert_not_awaited()
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_builder_chat_without_update_scope() -> None:
    role = _make_role(
        scopes=frozenset({"workspace:update", "agent:execute", "agent:read"})
    )
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id,
                    title="Chat 1",
                    created_by=role.user_id,
                    entity_type=AgentSessionEntity.AGENT_PRESET_BUILDER.value,
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Should not be called"),
        ) as extract_mock,
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 1")

    assert outcome == "skipped"
    extract_mock.assert_not_awaited()
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_workspace_chat_when_unentitled() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=False),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 1", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Should not be called"),
        ) as extract_mock,
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 1")

    assert outcome == "skipped"
    extract_mock.assert_not_awaited()
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_extract_title_prompt_uses_quoted_slack_message() -> None:
    role = _make_role()
    svc, _ = _make_service(role)
    session_id = uuid.uuid4()
    channel_msg = ChannelMessage(
        provider=ChannelBotProvider.SLACK,
        text="   ",
        sender=ChannelMessageSender(provider_user_id="U123", name="Analyst"),
        quoted=[
            QuotedMessage(
                kind=QuotedMessageKind.FORWARDED,
                author="SOC Bot",
                text="Investigate anomalous AWS CloudTrail DeleteTrail alert",
            )
        ],
    )

    with patch.object(
        svc,
        "list_messages",
        AsyncMock(
            return_value=[SimpleNamespace(channel_message=channel_msg, message=None)]
        ),
    ):
        prompt = await svc.extract_title_prompt_for_session(session_id)

    assert prompt == "Investigate anomalous AWS CloudTrail DeleteTrail alert"


@pytest.mark.anyio
async def test_retitle_broken_session_skips_when_title_changed_concurrently() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id,
                    title="User Manually Renamed This",
                    created_by=role.user_id,
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Should not be called"),
        ) as extract_mock,
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 3")

    assert outcome == "skipped"
    extract_mock.assert_not_awaited()
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_when_no_user_prompt() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="As", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value=None),
        ),
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="As")

    assert outcome == "skipped"
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_skips_when_llm_returns_broken_title() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 1", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Check alert queue"),
        ),
        patch(
            "tracecat.agent.session.service.generate_session_title",
            AsyncMock(return_value="Chat"),
        ),
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 1")

    assert outcome == "skipped"
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_retitle_broken_session_returns_failed_on_llm_error() -> None:
    role = _make_role()
    svc, db_session = _make_service(role)
    session_id = uuid.uuid4()

    with (
        patch(
            "tracecat.agent.session.service.is_workspace_chat_entitled",
            AsyncMock(return_value=True),
        ),
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=_make_session(
                    session_id=session_id, title="Chat 2", created_by=role.user_id
                )
            ),
        ),
        patch.object(
            svc,
            "extract_title_prompt_for_session",
            AsyncMock(return_value="Analyze firewall drop logs"),
        ),
        patch(
            "tracecat.agent.session.service.generate_session_title",
            AsyncMock(side_effect=LLMCompletionError("LLM gateway timeout")),
        ),
    ):
        outcome = await svc.retitle_broken_session(session_id, expected_title="Chat 2")

    assert outcome == "failed"
    db_session.execute.assert_not_awaited()


@pytest.mark.anyio
async def test_workflow_tracks_progress_across_outcomes() -> None:
    role = _make_role()
    candidates = [
        BrokenSessionCandidate(session_id=uuid.uuid4(), expected_title="Chat 1"),
        BrokenSessionCandidate(session_id=uuid.uuid4(), expected_title="As"),
        BrokenSessionCandidate(session_id=uuid.uuid4(), expected_title="Chat 3"),
    ]
    call_idx = 0

    async def fake_execute_activity(activity_fn, arg, **kwargs):
        nonlocal call_idx
        if activity_fn.__name__ == "list_broken_title_sessions_activity":
            return candidates
        call_idx += 1
        if call_idx == 1:
            return RetitleSingleSessionResult(outcome="renamed")
        if call_idx == 2:
            return RetitleSingleSessionResult(outcome="skipped")
        raise ActivityError(
            "activity failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="worker",
            activity_type="retitle_single_session_activity",
            activity_id="3",
            retry_state=None,
        )

    wf = RetitleBrokenSessionsWorkflow()
    with patch(
        "tracecat.agent.session.retitle_workflow.workflow.execute_activity",
        side_effect=fake_execute_activity,
    ):
        result = await wf.run(RetitleBrokenSessionsInput(role=role))

    assert result == RetitleBrokenSessionsProgress(
        status="completed",
        total=3,
        processed=3,
        renamed=1,
        skipped=1,
        failed=1,
    )
    assert wf.get_progress() == result


@pytest.mark.anyio
async def test_workflow_completes_immediately_when_no_candidates() -> None:
    wf = RetitleBrokenSessionsWorkflow()
    with patch(
        "tracecat.agent.session.retitle_workflow.workflow.execute_activity",
        AsyncMock(return_value=[]),
    ):
        result = await wf.run(RetitleBrokenSessionsInput(role=_make_role()))

    assert result == RetitleBrokenSessionsProgress(
        status="completed",
        total=0,
        processed=0,
        renamed=0,
        skipped=0,
        failed=0,
    )


@pytest.mark.anyio
async def test_get_status_returns_idle_when_workflow_not_found() -> None:
    workspace_id = uuid.uuid4()
    handle = MagicMock()
    handle.describe = AsyncMock(
        side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await get_retitle_job_status(workspace_id)

    assert progress is not None
    assert progress.status == "idle"
    assert progress.id is None
    client.get_workflow_handle.assert_called_once_with(
        retitle_workflow_id(workspace_id),
        run_id=None,
    )


@pytest.mark.anyio
async def test_get_status_returns_none_for_missing_job_id() -> None:
    workspace_id = uuid.uuid4()
    job_id = str(uuid.uuid4())
    handle = MagicMock()
    handle.describe = AsyncMock(
        side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await get_retitle_job_status(workspace_id, job_id=job_id)

    assert progress is None
    client.get_workflow_handle.assert_called_once_with(
        retitle_workflow_id(workspace_id),
        run_id=job_id,
    )


@pytest.mark.anyio
async def test_get_status_queries_running_workflow() -> None:
    workspace_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    expected = RetitleBrokenSessionsProgress(
        status="running", total=10, processed=4, renamed=3, skipped=1, failed=0
    )
    handle = MagicMock()
    handle.describe = AsyncMock(
        return_value=SimpleNamespace(
            status=WorkflowExecutionStatus.RUNNING, run_id=run_id
        )
    )
    handle.query = AsyncMock(return_value=expected)
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await get_retitle_job_status(workspace_id)

    assert progress == expected.model_copy(update={"id": run_id})
    handle.query.assert_awaited_once()


@pytest.mark.anyio
async def test_start_job_starts_workflow_and_returns_running() -> None:
    role = _make_role()
    assert role.workspace_id is not None
    run_id = str(uuid.uuid4())
    expected = RetitleBrokenSessionsProgress(status="running")
    handle = MagicMock()
    handle.describe = AsyncMock(
        return_value=SimpleNamespace(
            status=WorkflowExecutionStatus.RUNNING, run_id=run_id
        )
    )
    handle.query = AsyncMock(return_value=expected)
    client = MagicMock()
    client.start_workflow = AsyncMock(return_value=handle)
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await start_retitle_job(role)

    assert progress.status == "running"
    assert progress.id == run_id
    client.start_workflow.assert_awaited_once()
