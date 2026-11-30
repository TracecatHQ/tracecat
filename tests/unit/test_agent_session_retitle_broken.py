"""Unit tests for bulk broken-title regeneration service, workflow, and status helpers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import ActivityError
from temporalio.service import RPCError, RPCStatusCode

from tracecat.agent.llm import LLMCompletionError
from tracecat.agent.session.retitle_workflow import (
    BrokenSessionCandidate,
    RetitleBrokenSessionsInput,
    RetitleBrokenSessionsProgress,
    RetitleBrokenSessionsWorkflow,
    RetitleSingleSessionResult,
    get_retitle_broken_sessions_status,
    retitle_workflow_id,
    start_retitle_broken_sessions_job,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.auth.types import Role


def _make_role() -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )


def _make_service(role: Role | None = None) -> tuple[AgentSessionService, AsyncMock]:
    db_session = AsyncMock()
    db_session.commit = AsyncMock()
    svc = AgentSessionService(db_session, role or _make_role())
    return svc, db_session


@pytest.mark.anyio
async def test_retitle_broken_session_renames_when_title_matches() -> None:
    svc, db_session = _make_service()
    session_id = uuid.uuid4()
    update_result = MagicMock(rowcount=1)
    db_session.execute = AsyncMock(return_value=update_result)

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(return_value=SimpleNamespace(id=session_id, title="Chat 3")),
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
async def test_retitle_broken_session_skips_when_title_changed_concurrently() -> None:
    svc, db_session = _make_service()
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(
                return_value=SimpleNamespace(
                    id=session_id, title="User Manually Renamed This"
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
    svc, db_session = _make_service()
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(return_value=SimpleNamespace(id=session_id, title="As")),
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
    svc, db_session = _make_service()
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(return_value=SimpleNamespace(id=session_id, title="Chat 1")),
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
    svc, db_session = _make_service()
    session_id = uuid.uuid4()

    with (
        patch.object(
            svc,
            "get_session",
            AsyncMock(return_value=SimpleNamespace(id=session_id, title="Chat 2")),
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
        progress = await get_retitle_broken_sessions_status(workspace_id)

    assert progress.status == "idle"
    client.get_workflow_handle.assert_called_once_with(
        retitle_workflow_id(workspace_id)
    )


@pytest.mark.anyio
async def test_get_status_queries_running_workflow() -> None:
    workspace_id = uuid.uuid4()
    expected = RetitleBrokenSessionsProgress(
        status="running", total=10, processed=4, renamed=3, skipped=1, failed=0
    )
    handle = MagicMock()
    handle.describe = AsyncMock(
        return_value=SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)
    )
    handle.query = AsyncMock(return_value=expected)
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await get_retitle_broken_sessions_status(workspace_id)

    assert progress == expected
    handle.query.assert_awaited_once()


@pytest.mark.anyio
async def test_start_job_starts_workflow_and_returns_running() -> None:
    role = _make_role()
    assert role.workspace_id is not None
    expected = RetitleBrokenSessionsProgress(status="running")
    handle = MagicMock()
    handle.describe = AsyncMock(
        return_value=SimpleNamespace(status=WorkflowExecutionStatus.RUNNING)
    )
    handle.query = AsyncMock(return_value=expected)
    client = MagicMock()
    client.start_workflow = AsyncMock(return_value=handle)
    client.get_workflow_handle.return_value = handle

    with patch(
        "tracecat.agent.session.retitle_workflow.get_temporal_client",
        AsyncMock(return_value=client),
    ):
        progress = await start_retitle_broken_sessions_job(role)

    assert progress.status == "running"
    client.start_workflow.assert_awaited_once()
