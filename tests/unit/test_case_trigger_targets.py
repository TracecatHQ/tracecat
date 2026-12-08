"""Case triggers that start their bound targets (``trigger_targets``).

A case trigger whose only online target is its own workflow runs today's code.
Any other set of targets starts each target through the shared start step,
once per case event. Without ``trigger_targets`` only own workflows start.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncGenerator, Iterator, Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracecat.auth.executor_tokens import mint_executor_token
from tracecat.auth.types import Role
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.event_schemas import CommentCreatedEvent, UpdatedEvent
from tracecat.cases.events import CaseEventsService
from tracecat.cases.schemas import CaseCommentWorkflowStatus, CaseCreate
from tracecat.cases.service import CasesService
from tracecat.cases.triggers.dispatch import (
    CaseTriggerOutboxDispatcher,
    case_trigger_exec_id,
    list_outbox_row_ids,
)
from tracecat.cases.triggers.types import (
    AGENT_CASE_EVENT_NOTICE,
    CaseCommentWorkflowTrigger,
)
from tracecat.contexts import ctx_agent_session_id, ctx_run, ctx_trigger_chain
from tracecat.db.engine import get_async_session
from tracecat.db.models import (
    AgentPreset,
    Case,
    CaseComment,
    CaseEvent,
    CaseTrigger,
    CaseTriggerOutbox,
    Trigger,
    TriggerBinding,
    Workflow,
)
from tracecat.exceptions import EntitlementRequired, ScopeDeniedError
from tracecat.executor.action_gateway.app import create_app
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.chain import TRIGGER_CHAIN_MAX_LENGTH
from tracecat.triggers.dispatch_types import PublishedWorkflow
from tracecat.triggers.enums import (
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    CaseEventTriggerConfig,
    CaseEventTriggerConfigRead,
    TriggerBindingCreate,
    TriggerCreate,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.triggers.start import trigger_exec_id, trigger_run_uuid
from tracecat.workflow.case_triggers.schemas import CaseTriggerUpdate
from tracecat.workflow.case_triggers.service import CaseTriggersService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


# ----- Fixtures and helpers -----


@pytest.fixture(autouse=True)
def stub_case_duration_sync() -> Iterator[None]:
    with patch(
        "tracecat.cases.events.enqueue_case_duration_sync_after_commit",
        return_value=None,
    ):
        yield


@pytest.fixture
def bypass_session(session: AsyncSession) -> Iterator[None]:
    """Route the dispatcher's privileged sessions to the test transaction."""

    @contextlib.asynccontextmanager
    async def _session() -> AsyncGenerator[AsyncSession, None]:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise

    with patch(
        "tracecat.cases.triggers.dispatch.get_async_session_bypass_rls_context_manager",
        _session,
    ):
        yield


@pytest.fixture
async def test_case(session: AsyncSession, svc_role: Role) -> Case:
    return await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Targets test case",
            description="Case trigger targets test",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )


class _Entitlements:
    """Every plan feature on, except ``trigger_targets`` until granted."""

    def __init__(self) -> None:
        self.trigger_targets = False
        self.checked: list[Entitlement] = []

    async def is_org_entitled(
        self,
        _: AsyncSession,
        __: uuid.UUID,
        entitlement: Entitlement,
        *,
        use_cache: bool = True,  # noqa: ARG002
    ) -> bool:
        self.checked.append(entitlement)
        if entitlement == Entitlement.TRIGGER_TARGETS:
            return self.trigger_targets
        return True


@pytest.fixture
def entitlements(monkeypatch: pytest.MonkeyPatch) -> _Entitlements:
    state = _Entitlements()
    monkeypatch.setattr(
        "tracecat.cases.triggers.dispatch.is_org_entitled", state.is_org_entitled
    )

    async def _has_entitlement(_: Any, entitlement: Entitlement) -> bool:
        return await state.is_org_entitled(MagicMock(), uuid.uuid4(), entitlement)

    monkeypatch.setattr(
        "tracecat.service.BaseWorkspaceService.has_entitlement", _has_entitlement
    )
    return state


async def _add_workflow(session: AsyncSession, role: Role) -> uuid.UUID:
    assert role.workspace_id is not None
    workflow = Workflow(
        title=f"Target {uuid.uuid4().hex[:8]}",
        description="Test workflow",
        status="offline",
        workspace_id=role.workspace_id,
    )
    session.add(workflow)
    await session.flush()
    return workflow.id


async def _add_preset(session: AsyncSession, role: Role) -> uuid.UUID:
    assert role.workspace_id is not None
    preset = AgentPreset(
        workspace_id=role.workspace_id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.flush()
    return preset.id


async def _add_case_trigger(
    session: AsyncSession,
    role: Role,
    *,
    own_workflow: bool = True,
    event_types: tuple[str, ...] = ("case_updated",),
) -> CaseTrigger:
    """An online case trigger with its trigger row and, if it has an own
    workflow, that workflow's binding (as the case trigger service writes
    them)."""
    assert role.workspace_id is not None
    workflow_id = await _add_workflow(session, role) if own_workflow else None
    trigger = Trigger(
        id=uuid.uuid4(),
        workspace_id=role.workspace_id,
        kind=TriggerKind.CASE_TRIGGER.value,
        name="Case updates",
        status="online",
    )
    session.add(trigger)
    await session.flush()
    if workflow_id is not None:
        session.add(_workflow_binding(role, trigger.id, workflow_id))
    case_trigger = CaseTrigger(
        workspace_id=role.workspace_id,
        workflow_id=workflow_id,
        status="online",
        event_types=list(event_types),
        tag_filters=[],
        trigger_id=trigger.id,
    )
    session.add(case_trigger)
    await session.commit()
    return case_trigger


def _workflow_binding(
    role: Role, trigger_id: uuid.UUID, workflow_id: uuid.UUID
) -> TriggerBinding:
    assert role.workspace_id is not None
    return TriggerBinding(
        workspace_id=role.workspace_id,
        trigger_id=trigger_id,
        target_type=TriggerTargetType.WORKFLOW.value,
        workflow_id=workflow_id,
        status="online",
    )


async def _bind_workflow(
    session: AsyncSession, role: Role, case_trigger: CaseTrigger
) -> TriggerBinding:
    assert case_trigger.trigger_id is not None
    binding = _workflow_binding(
        role, case_trigger.trigger_id, await _add_workflow(session, role)
    )
    session.add(binding)
    await session.commit()
    return binding


async def _bind_agent(
    session: AsyncSession, role: Role, case_trigger: CaseTrigger
) -> TriggerBinding:
    assert role.workspace_id is not None
    assert case_trigger.trigger_id is not None
    binding = TriggerBinding(
        workspace_id=role.workspace_id,
        trigger_id=case_trigger.trigger_id,
        target_type=TriggerTargetType.AGENT.value,
        agent_preset_id=await _add_preset(session, role),
        instruction="Triage this case",
        status="online",
    )
    session.add(binding)
    await session.commit()
    return binding


async def _update_event(session: AsyncSession, role: Role, case: Case) -> CaseEvent:
    event = await CaseEventsService(session=session, role=role).create_event(
        case, UpdatedEvent(field="summary", old="a", new="b")
    )
    await session.commit()
    return event


async def _outbox_count(session: AsyncSession) -> int:
    return len((await session.scalars(select(CaseTriggerOutbox.id))).all())


async def _dispatch_rows() -> None:
    for row_id in await list_outbox_row_ids():
        await CaseTriggerOutboxDispatcher().dispatch_row(row_id)


class _WorkerKilled(BaseException):
    """A worker killed mid-row: nothing in the dispatcher catches it."""


class _Starts:
    """Temporal and agent starts, recorded instead of made."""

    def __init__(self) -> None:
        # Today's path calls the executions service directly.
        self.service = MagicMock()
        self.workflow = AsyncMock()
        self.service.create_workflow_execution_wait_for_start = self.workflow
        self.agent = AsyncMock(return_value="started")

    def workflow_exec_ids(self) -> list[str]:
        return [call.kwargs["wf_exec_id"] for call in self.workflow.await_args_list]


@pytest.fixture
def starts(monkeypatch: pytest.MonkeyPatch) -> _Starts:
    state = _Starts()
    monkeypatch.setattr(
        "tracecat.cases.triggers.dispatch.WorkflowExecutionsService.connect",
        AsyncMock(return_value=state.service),
    )
    # Today's path reads the definition itself.
    monkeypatch.setattr(
        "tracecat.cases.triggers.dispatch.WorkflowDefinitionsService.get_definition_by_workflow_id",
        AsyncMock(
            return_value=MagicMock(
                workflow=MagicMock(version=1),
                version=1,
                content={"stub": True},
                registry_lock=None,
            )
        ),
    )
    monkeypatch.setattr(
        "tracecat.cases.triggers.dispatch.DSLInput.model_validate",
        MagicMock(return_value=MagicMock()),
    )

    # The new path reads published definitions through the shared start step.
    async def _published(
        _: AsyncSession, workflow_ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, PublishedWorkflow]:
        return {
            workflow_id: PublishedWorkflow(dsl=MagicMock(), registry_lock=None)
            for workflow_id in workflow_ids
        }

    monkeypatch.setattr("tracecat.triggers.start.published_workflows", _published)
    monkeypatch.setattr("tracecat.triggers.start.start_agent_target", state.agent)

    @contextlib.asynccontextmanager
    async def _sessions(**_: Any) -> AsyncGenerator[MagicMock, None]:
        yield MagicMock()

    monkeypatch.setattr(
        "tracecat.cases.triggers.dispatch.AgentSessionService.with_session", _sessions
    )
    return state


# ----- Dispatch -----


@pytest.mark.usefixtures("bypass_session")
class TestDispatch:
    async def test_own_workflow_only_runs_todays_code(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """With the entitlement, a trigger whose only target is its own
        workflow starts it as today with the same run ID and carries its
        trigger chain so its own case updates cannot loop."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None and trigger.trigger_id is not None
        own_workflow_id = trigger.workflow_id
        event = await _update_event(session, svc_role, test_case)

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(event.id, own_workflow_id)
        ]
        [call] = starts.workflow.await_args_list
        assert call.kwargs["trigger_chain"] == [trigger.trigger_id]
        assert call.kwargs["trigger_id"] == trigger.trigger_id
        starts.agent.assert_not_awaited()
        assert await _outbox_count(session) == 0

    async def test_without_the_entitlement_only_the_own_workflow_starts(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """Decision 2a: extra targets stop, the own workflow keeps running,
        and a trigger with no workflow of its own starts nothing."""
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None and trigger.trigger_id is not None
        own_workflow_id = trigger.workflow_id
        await _bind_workflow(session, svc_role, trigger)
        await _bind_agent(session, svc_role, trigger)
        standalone = await _add_case_trigger(session, svc_role, own_workflow=False)
        await _bind_workflow(session, svc_role, standalone)
        event = await _update_event(session, svc_role, test_case)

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(event.id, own_workflow_id)
        ]
        [call] = starts.workflow.await_args_list
        assert call.kwargs["trigger_chain"] == [trigger.trigger_id]
        starts.agent.assert_not_awaited()
        assert await _outbox_count(session) == 0
        # Checked once for the batch, not per trigger.
        assert entitlements.checked.count(Entitlement.TRIGGER_TARGETS) == 1

    async def test_without_the_entitlement_nothing_more_is_checked_for_unlinked(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A case trigger with no trigger row (never shown in the Triggers
        tab) runs today's code without an entitlement lookup."""
        assert svc_role.workspace_id is not None
        workflow_id = await _add_workflow(session, svc_role)
        unlinked = CaseTrigger(
            workspace_id=svc_role.workspace_id,
            workflow_id=workflow_id,
            status="online",
            event_types=["case_updated"],
            tag_filters=[],
        )
        session.add(unlinked)
        await session.commit()
        event = await _update_event(session, svc_role, test_case)

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(event.id, workflow_id)
        ]
        [call] = starts.workflow.await_args_list
        assert call.kwargs["trigger_id"] is None
        assert call.kwargs["trigger_chain"] == [unlinked.id]
        assert Entitlement.TRIGGER_TARGETS not in entitlements.checked

    async def test_extra_workflow_and_agent_each_start_once(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None and trigger.trigger_id is not None
        own_workflow_id, trigger_id = trigger.workflow_id, trigger.trigger_id
        extra = await _bind_workflow(session, svc_role, trigger)
        assert extra.workflow_id is not None
        extra_id, extra_workflow_id = extra.id, extra.workflow_id
        agent = await _bind_agent(session, svc_role, trigger)
        agent_binding_id = agent.id
        event = await _update_event(session, svc_role, test_case)

        await _dispatch_rows()

        # The own workflow keeps today's run ID; the other gets the shared one.
        assert sorted(starts.workflow_exec_ids()) == sorted(
            [
                case_trigger_exec_id(event.id, own_workflow_id),
                trigger_exec_id(extra_id, str(event.id), extra_workflow_id),
            ]
        )
        for call in starts.workflow.await_args_list:
            assert call.kwargs["trigger_chain"] == [trigger_id]
            assert call.kwargs["trigger_id"] == trigger_id
            assert call.kwargs["payload"]["case_id"] == str(test_case.id)
            assert call.kwargs["payload"]["event"]["id"] == str(event.id)
        [agent_call] = starts.agent.await_args_list
        assert agent_call.kwargs["occurrence_key"] == str(event.id)
        assert agent_call.kwargs["target"].binding_id == agent_binding_id
        assert agent_call.kwargs["trigger_chain"] == [trigger_id]
        message = agent_call.kwargs["message"]
        assert message.startswith("Triage this case")
        assert AGENT_CASE_EVENT_NOTICE in message
        assert str(event.id) in message
        assert await _outbox_count(session) == 0

    async def test_trigger_with_no_own_workflow_starts_its_targets(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role, own_workflow=False)
        binding = await _bind_workflow(session, svc_role, trigger)
        assert binding.workflow_id is not None
        await _bind_agent(session, svc_role, trigger)
        event = await _update_event(session, svc_role, test_case)
        expected = trigger_exec_id(binding.id, str(event.id), binding.workflow_id)

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [expected]
        assert starts.agent.await_count == 1

    async def test_retry_after_a_failed_start_starts_nothing_twice(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A start that fails keeps the row; the retry repeats the event with
        the same run IDs, so the target that started is rejected as a
        duplicate and the row then goes."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        await _bind_agent(session, svc_role, trigger)
        await _update_event(session, svc_role, test_case)
        starts.agent.side_effect = [RuntimeError("provider down"), "started"]

        with pytest.raises(RuntimeError, match="provider down"):
            await _dispatch_rows()
        assert await _outbox_count(session) == 1
        first_ids = starts.workflow_exec_ids()
        assert len(first_ids) == 1

        # The row sits out the retry delay; dispatch it directly.
        starts.workflow.side_effect = WorkflowAlreadyStartedError("wf", "DSLWorkflow")
        (row_id,) = (
            await session.scalars(select(CaseTriggerOutbox.surrogate_id))
        ).all()
        await CaseTriggerOutboxDispatcher().dispatch_row(row_id)

        assert starts.workflow_exec_ids() == [*first_ids, *first_ids]
        assert starts.agent.await_count == 2
        first, second = starts.agent.await_args_list
        assert first.kwargs["occurrence_key"] == second.kwargs["occurrence_key"]
        assert await _outbox_count(session) == 0

    async def test_dispatcher_crash_mid_row_leaves_it_for_another_try(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A dispatcher that dies after some starts rolls the row back; the
        next one starts the same run IDs, so each target runs once."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        await _bind_workflow(session, svc_role, trigger)
        await _update_event(session, svc_role, test_case)
        calls = 0

        async def _crash_after_first(**_: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise _WorkerKilled

        starts.workflow.side_effect = _crash_after_first
        with pytest.raises(_WorkerKilled):
            await _dispatch_rows()
        await session.rollback()
        assert await _outbox_count(session) == 1
        crashed_ids = starts.workflow_exec_ids()

        starts.workflow.side_effect = None
        await _dispatch_rows()

        retried_ids = starts.workflow_exec_ids()[len(crashed_ids) :]
        assert set(crashed_ids) <= set(retried_ids)
        assert len(set(retried_ids)) == 2
        assert await _outbox_count(session) == 0

    async def test_target_that_can_never_start_is_dropped(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unpublished workflow or a deleted preset loses that event for
        that target only; the other targets start and the row goes."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None
        own_workflow_id = trigger.workflow_id
        await _bind_workflow(session, svc_role, trigger)
        await _bind_agent(session, svc_role, trigger)
        event = await _update_event(session, svc_role, test_case)

        async def _only_own(
            _: AsyncSession, __: set[uuid.UUID]
        ) -> dict[uuid.UUID, PublishedWorkflow]:
            return {
                own_workflow_id: PublishedWorkflow(dsl=MagicMock(), registry_lock=None)
            }

        monkeypatch.setattr("tracecat.triggers.start.published_workflows", _only_own)
        monkeypatch.setattr(
            "tracecat.triggers.start.live_presets", AsyncMock(return_value=set())
        )

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(event.id, own_workflow_id)
        ]
        starts.agent.assert_not_awaited()
        assert await _outbox_count(session) == 0
        # Not disabled, unlike an own workflow on today's path.
        status = await session.scalar(
            select(CaseTrigger.status).where(CaseTrigger.id == trigger.id)
        )
        assert status == "online"

    async def test_comment_picked_workflow_is_not_started_again(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A workflow a comment picked runs once, with the comment's inputs,
        even when a trigger on the new path also targets it."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(
            session, svc_role, event_types=("comment_created",)
        )
        picked = await _bind_workflow(session, svc_role, trigger)
        assert picked.workflow_id is not None and trigger.workflow_id is not None
        picked_workflow_id, own_workflow_id = picked.workflow_id, trigger.workflow_id
        exec_id = generate_exec_id(WorkflowUUID.new(picked_workflow_id))
        comment = CaseComment(
            workspace_id=test_case.workspace_id,
            case_id=test_case.id,
            content="Run this",
            workflow_id=picked_workflow_id,
            workflow_wf_exec_id=exec_id,
            workflow_status=CaseCommentWorkflowStatus.RUNNING.value,
        )
        session.add(comment)
        await session.flush()
        event = await CaseEventsService(session=session, role=svc_role).create_event(
            test_case,
            CommentCreatedEvent(comment_id=comment.id, thread_root_id=comment.id),
            comment_workflow=CaseCommentWorkflowTrigger(
                workflow_id=picked_workflow_id,
                wf_exec_id=exec_id,
                comment_id=comment.id,
                comment="Run this",
                triggered_by_type="service",
            ),
        )
        await session.commit()

        await _dispatch_rows()

        assert sorted(starts.workflow_exec_ids()) == sorted(
            [exec_id, case_trigger_exec_id(event.id, own_workflow_id)]
        )

    async def test_comment_from_case_trigger_work_follows_chain_rule(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A comment that picks a workflow, posted under a trigger chain, runs
        the picked workflow carrying the chain, skips configured triggers
        already in the chain, and fires other matching triggers with the
        extended chain."""
        entitlements.trigger_targets = True
        trigger_a = await _add_case_trigger(
            session, svc_role, event_types=("comment_created",)
        )
        trigger_b = await _add_case_trigger(
            session, svc_role, event_types=("comment_created",)
        )
        assert trigger_a.trigger_id is not None and trigger_b.trigger_id is not None
        assert trigger_b.workflow_id is not None
        trigger_a_id, trigger_b_id = trigger_a.trigger_id, trigger_b.trigger_id
        trigger_b_workflow_id = trigger_b.workflow_id
        await _bind_agent(session, svc_role, trigger_a)
        agent_b = await _bind_agent(session, svc_role, trigger_b)
        agent_b_binding_id = agent_b.id
        picked_workflow_id = await _add_workflow(session, svc_role)
        exec_id = generate_exec_id(WorkflowUUID.new(picked_workflow_id))
        comment = CaseComment(
            workspace_id=test_case.workspace_id,
            case_id=test_case.id,
            content="Run this",
            workflow_id=picked_workflow_id,
            workflow_wf_exec_id=exec_id,
            workflow_status=CaseCommentWorkflowStatus.RUNNING.value,
        )
        session.add(comment)
        await session.flush()
        token = ctx_trigger_chain.set((trigger_a_id,))
        try:
            event = await CaseEventsService(
                session=session, role=svc_role
            ).create_event(
                test_case,
                CommentCreatedEvent(comment_id=comment.id, thread_root_id=comment.id),
                comment_workflow=CaseCommentWorkflowTrigger(
                    workflow_id=picked_workflow_id,
                    wf_exec_id=exec_id,
                    comment_id=comment.id,
                    comment="Run this",
                    triggered_by_type="service",
                ),
            )
        finally:
            ctx_trigger_chain.reset(token)
        await session.commit()

        await _dispatch_rows()

        expected_b_exec_id = case_trigger_exec_id(event.id, trigger_b_workflow_id)
        assert sorted(starts.workflow_exec_ids()) == sorted(
            [exec_id, expected_b_exec_id]
        )
        calls_by_exec_id = {
            call.kwargs["wf_exec_id"]: call for call in starts.workflow.await_args_list
        }
        assert calls_by_exec_id[exec_id].kwargs["trigger_chain"] == [trigger_a_id]
        assert calls_by_exec_id[expected_b_exec_id].kwargs["trigger_chain"] == [
            trigger_a_id,
            trigger_b_id,
        ]
        [agent_call] = starts.agent.await_args_list
        assert agent_call.kwargs["target"].binding_id == agent_b_binding_id
        assert agent_call.kwargs["trigger_chain"] == [trigger_a_id, trigger_b_id]
        assert await _outbox_count(session) == 0


# ----- Loop guard -----


async def _patch_case_as_executor(
    session: AsyncSession,
    *,
    role: Role,
    case_id: uuid.UUID,
    workflow_id: uuid.UUID,
    wf_exec_id: str,
    trigger_chain: Sequence[uuid.UUID],
    body: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> httpx.Response:
    """Update a case through the internal router with a signed executor token.

    Mirrors what a workflow action sends to the Action Gateway: verified
    executor JWT (carrying ``trigger_chain``) and no in-process ``ctx_run``.
    """
    assert role.workspace_id is not None
    monkeypatch.setattr(
        "tracecat.auth.credentials._get_workspace_org_id",
        AsyncMock(return_value=role.organization_id),
    )
    token = mint_executor_token(
        workspace_id=role.workspace_id,
        user_id=None,
        execution_origin="workflow",
        root_action="core.cases.update_case",
        wf_id=str(WorkflowUUID.new(workflow_id)),
        wf_exec_id=wf_exec_id,
        trigger_chain=trigger_chain,
    )
    app = create_app()

    async def _override_session() -> AsyncSession:
        return session

    app.dependency_overrides[get_async_session] = _override_session
    chain_reset = ctx_trigger_chain.set(())
    agent_reset = ctx_agent_session_id.set(None)
    run_reset = ctx_run.set(None)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            return await client.patch(
                f"/internal/cases/{case_id}",
                headers={"Authorization": f"Bearer {token}"},
                json=body,
            )
    finally:
        ctx_run.reset(run_reset)
        ctx_agent_session_id.reset(agent_reset)
        ctx_trigger_chain.reset(chain_reset)


@pytest.mark.usefixtures("bypass_session")
class TestLoopGuard:
    async def test_change_with_no_chain_fires_everything_as_before(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """A user edit with no chain writes extras=None and fires all matching
        triggers (own workflow and bound targets)."""
        entitlements.trigger_targets = True
        trigger_a = await _add_case_trigger(session, svc_role)
        trigger_b = await _add_case_trigger(session, svc_role)
        assert trigger_a.workflow_id is not None and trigger_a.trigger_id is not None
        assert trigger_b.workflow_id is not None and trigger_b.trigger_id is not None
        wf_a_id, trigger_a_id = trigger_a.workflow_id, trigger_a.trigger_id
        wf_b_id, trigger_b_id = trigger_b.workflow_id, trigger_b.trigger_id
        extra_b = await _bind_workflow(session, svc_role, trigger_b)
        assert extra_b.workflow_id is not None
        extra_b_id, extra_b_wf_id = extra_b.id, extra_b.workflow_id
        agent_b = await _bind_agent(session, svc_role, trigger_b)
        agent_b_id = agent_b.id

        event = await _update_event(session, svc_role, test_case)
        rows = (await session.scalars(select(CaseTriggerOutbox))).all()
        assert len(rows) == 1
        assert rows[0].extras is None

        await _dispatch_rows()

        assert sorted(starts.workflow_exec_ids()) == sorted(
            [
                case_trigger_exec_id(event.id, wf_a_id),
                case_trigger_exec_id(event.id, wf_b_id),
                trigger_exec_id(extra_b_id, str(event.id), extra_b_wf_id),
            ]
        )
        calls_by_exec_id = {
            call.kwargs["wf_exec_id"]: call for call in starts.workflow.await_args_list
        }
        assert calls_by_exec_id[case_trigger_exec_id(event.id, wf_a_id)].kwargs[
            "trigger_chain"
        ] == [trigger_a_id]
        assert calls_by_exec_id[case_trigger_exec_id(event.id, wf_b_id)].kwargs[
            "trigger_chain"
        ] == [trigger_b_id]
        [agent_call] = starts.agent.await_args_list
        assert agent_call.kwargs["target"].binding_id == agent_b_id
        assert agent_call.kwargs["trigger_chain"] == [trigger_b_id]
        assert await _outbox_count(session) == 0

    @pytest.mark.parametrize("trigger_targets", [False, True])
    @pytest.mark.parametrize("linked", [True, False])
    async def test_own_workflow_action_updating_case_via_internal_router_does_not_loop(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
        trigger_targets: bool,
        linked: bool,
    ) -> None:
        """ENG-2672: a case-trigger-started own-workflow run updating the case
        through the internal cases router (with an executor token, no run
        context) must not re-fire its own trigger, with or without
        ``trigger_targets`` and whether linked or unlinked."""
        assert svc_role.workspace_id is not None
        entitlements.trigger_targets = trigger_targets
        if linked:
            trigger = await _add_case_trigger(session, svc_role)
            assert trigger.workflow_id is not None and trigger.trigger_id is not None
            expected_chain_id = trigger.trigger_id
        else:
            workflow_id = await _add_workflow(session, svc_role)
            trigger = CaseTrigger(
                workspace_id=svc_role.workspace_id,
                workflow_id=workflow_id,
                status="online",
                event_types=["case_updated"],
                tag_filters=[],
            )
            session.add(trigger)
            await session.commit()
            assert trigger.trigger_id is None
            expected_chain_id = trigger.id
        assert trigger.workflow_id is not None
        own_workflow_id = trigger.workflow_id

        # Initial human/external case update fires the case trigger once.
        event = await _update_event(session, svc_role, test_case)
        assert await _outbox_count(session) == 1

        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(event.id, own_workflow_id)
        ]
        assert await _outbox_count(session) == 0
        [start_call] = starts.workflow.await_args_list
        dispatched_chain = start_call.kwargs["trigger_chain"]
        assert dispatched_chain == [expected_chain_id]

        response = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=own_workflow_id,
            wf_exec_id=start_call.kwargs["wf_exec_id"],
            trigger_chain=dispatched_chain,
            body={"summary": "Updated by case-triggered workflow"},
            monkeypatch=monkeypatch,
        )

        assert response.status_code == 200, response.text
        assert response.json()["summary"] == "Updated by case-triggered workflow"

        # Confirm CasesService.update_case emitted a case_updated event without
        # wf_exec_id (so is_workflow_originated could not have suppressed it).
        latest_event = await session.scalar(
            select(CaseEvent)
            .where(
                CaseEvent.case_id == test_case.id,
                CaseEvent.type == CaseEventType.CASE_UPDATED,
            )
            .order_by(CaseEvent.surrogate_id.desc())
        )
        assert latest_event is not None
        assert latest_event.data is not None
        assert latest_event.data.get("new") == "Updated by case-triggered workflow"
        assert latest_event.data.get("wf_exec_id") is None

        # Outbox row carries the chain; dispatch skips A and deletes the row.
        outbox_rows = (await session.scalars(select(CaseTriggerOutbox))).all()
        assert len(outbox_rows) == 1
        assert outbox_rows[0].extras == {"trigger_chain": [str(expected_chain_id)]}

        await _dispatch_rows()

        assert starts.workflow.await_count == 1
        assert await _outbox_count(session) == 0

    @pytest.mark.parametrize("trigger_targets", [False, True])
    async def test_a_to_b_to_a_fires_b_once_and_stops_at_second_a(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
        trigger_targets: bool,
    ) -> None:
        """A → B works (B fires once with [A, B]); B updating the case does
        not re-fire A or B (A → B → A stops at the second A)."""
        entitlements.trigger_targets = trigger_targets
        trigger_a = await _add_case_trigger(
            session, svc_role, event_types=("case_updated",)
        )
        trigger_b = await _add_case_trigger(
            session, svc_role, event_types=("status_changed",)
        )
        assert trigger_a.workflow_id is not None and trigger_a.trigger_id is not None
        assert trigger_b.workflow_id is not None and trigger_b.trigger_id is not None
        wf_a_id, trigger_a_id = trigger_a.workflow_id, trigger_a.trigger_id
        wf_b_id, trigger_b_id = trigger_b.workflow_id, trigger_b.trigger_id

        # Step 1: external case_updated fires A with [A].
        initial_event = await _update_event(session, svc_role, test_case)
        await _dispatch_rows()

        assert starts.workflow_exec_ids() == [
            case_trigger_exec_id(initial_event.id, wf_a_id)
        ]
        [call_a] = starts.workflow.await_args_list
        assert call_a.kwargs["trigger_chain"] == [trigger_a_id]

        # Step 2: A's workflow updates both summary (case_updated) and status
        # (status_changed) through the internal router. A must not re-fire;
        # B must fire once carrying [A, B].
        resp_a = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=wf_a_id,
            wf_exec_id=call_a.kwargs["wf_exec_id"],
            trigger_chain=call_a.kwargs["trigger_chain"],
            body={
                "summary": "Updated by A",
                "status": CaseStatus.IN_PROGRESS.value,
            },
            monkeypatch=monkeypatch,
        )
        assert resp_a.status_code == 200, resp_a.text

        await _dispatch_rows()

        assert starts.workflow.await_count == 2
        call_b = starts.workflow.await_args_list[1]
        assert call_b.kwargs["wf_id"] == WorkflowUUID.new(wf_b_id)
        assert call_b.kwargs["trigger_chain"] == [trigger_a_id, trigger_b_id]
        assert await _outbox_count(session) == 0

        # Step 3: B's workflow updates summary (matching A) and status
        # (matching B). Neither A nor B may fire again.
        resp_b = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=wf_b_id,
            wf_exec_id=call_b.kwargs["wf_exec_id"],
            trigger_chain=call_b.kwargs["trigger_chain"],
            body={
                "summary": "Updated by B",
                "status": CaseStatus.RESOLVED.value,
            },
            monkeypatch=monkeypatch,
        )
        assert resp_b.status_code == 200, resp_b.text

        await _dispatch_rows()

        assert starts.workflow.await_count == 2
        assert await _outbox_count(session) == 0

    async def test_bound_targets_follow_chain_rule_for_workflows_and_agents(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Bound workflows and agents follow the same chain rule: A → B fires
        B's workflow and agent targets with [A, B], and neither A nor B
        re-fires on updates made under [A, B]."""
        entitlements.trigger_targets = True
        trigger_a = await _add_case_trigger(
            session, svc_role, event_types=("case_updated",)
        )
        trigger_b = await _add_case_trigger(
            session, svc_role, event_types=("status_changed",)
        )
        assert trigger_a.workflow_id is not None and trigger_a.trigger_id is not None
        assert trigger_b.workflow_id is not None and trigger_b.trigger_id is not None
        trigger_a_id, trigger_b_id = trigger_a.trigger_id, trigger_b.trigger_id
        extra_a = await _bind_workflow(session, svc_role, trigger_a)
        assert extra_a.workflow_id is not None
        extra_a_wf_id = extra_a.workflow_id
        agent_a = await _bind_agent(session, svc_role, trigger_a)
        agent_a_binding_id = agent_a.id
        extra_b = await _bind_workflow(session, svc_role, trigger_b)
        assert extra_b.workflow_id is not None
        extra_b_id, extra_b_wf_id = extra_b.id, extra_b.workflow_id
        agent_b = await _bind_agent(session, svc_role, trigger_b)
        agent_b_binding_id = agent_b.id

        # Step 1: external case_updated fires A's workflows and agent with [A].
        await _update_event(session, svc_role, test_case)
        await _dispatch_rows()

        assert starts.workflow.await_count == 2
        assert starts.agent.await_count == 1
        assert starts.agent.await_args_list[0].kwargs["target"].binding_id == (
            agent_a_binding_id
        )
        assert starts.agent.await_args_list[0].kwargs["trigger_chain"] == [trigger_a_id]
        a_extra_call = next(
            call
            for call in starts.workflow.await_args_list
            if call.kwargs["wf_id"] == WorkflowUUID.new(extra_a_wf_id)
        )
        assert a_extra_call.kwargs["trigger_chain"] == [trigger_a_id]

        # Step 2: A's bound workflow updates summary + status -> skips A, fires
        # B's workflows and agent with [A, B].
        resp_a = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=extra_a_wf_id,
            wf_exec_id=a_extra_call.kwargs["wf_exec_id"],
            trigger_chain=a_extra_call.kwargs["trigger_chain"],
            body={
                "summary": "Updated by bound A",
                "status": CaseStatus.IN_PROGRESS.value,
            },
            monkeypatch=monkeypatch,
        )
        assert resp_a.status_code == 200, resp_a.text

        await _dispatch_rows()

        assert starts.workflow.await_count == 4
        b_wf_calls = starts.workflow.await_args_list[2:]
        assert {call.kwargs["wf_id"] for call in b_wf_calls} == {
            WorkflowUUID.new(trigger_b.workflow_id),
            WorkflowUUID.new(extra_b_wf_id),
        }
        for call in b_wf_calls:
            assert call.kwargs["trigger_chain"] == [trigger_a_id, trigger_b_id]
        assert starts.agent.await_count == 2
        agent_b_call = starts.agent.await_args_list[1]
        assert agent_b_call.kwargs["target"].binding_id == agent_b_binding_id
        assert agent_b_call.kwargs["trigger_chain"] == [trigger_a_id, trigger_b_id]

        # Step 3: B's bound workflow (carrying [A, B]) updates summary + status
        # -> neither A nor B fires again (workflow or agent).
        b_extra_call = next(
            call
            for call in b_wf_calls
            if call.kwargs["wf_id"] == WorkflowUUID.new(extra_b_wf_id)
        )
        assert b_extra_call.kwargs["wf_exec_id"].startswith(
            WorkflowUUID.new(extra_b_wf_id).short()
        )
        assert extra_b_id is not None
        resp_b = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=extra_b_wf_id,
            wf_exec_id=b_extra_call.kwargs["wf_exec_id"],
            trigger_chain=b_extra_call.kwargs["trigger_chain"],
            body={
                "summary": "Updated by bound B",
                "status": CaseStatus.RESOLVED.value,
            },
            monkeypatch=monkeypatch,
        )
        assert resp_b.status_code == 200, resp_b.text

        await _dispatch_rows()

        assert starts.workflow.await_count == 4
        assert starts.agent.await_count == 2
        assert await _outbox_count(session) == 0

    async def test_cross_kind_chain_preserves_table_trigger_and_stops_reentry(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A case update made under a table trigger chain carries that trigger
        forward into the case-triggered run, and a chain [A, table] still skips
        A while firing B with [A, table, B]."""
        assert svc_role.workspace_id is not None
        trigger_a = await _add_case_trigger(session, svc_role)
        trigger_b = await _add_case_trigger(
            session, svc_role, event_types=("status_changed",)
        )
        assert trigger_a.workflow_id is not None and trigger_a.trigger_id is not None
        assert trigger_b.workflow_id is not None and trigger_b.trigger_id is not None
        table_trigger_id = uuid.uuid4()

        # Table trigger -> case update -> fires A with [table, A].
        resp_1 = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=trigger_a.workflow_id,
            wf_exec_id=generate_exec_id(WorkflowUUID.new(trigger_a.workflow_id)),
            trigger_chain=[table_trigger_id],
            body={"summary": "Updated by table-triggered run"},
            monkeypatch=monkeypatch,
        )
        assert resp_1.status_code == 200, resp_1.text
        await _dispatch_rows()

        [call_1] = starts.workflow.await_args_list
        assert call_1.kwargs["wf_id"] == WorkflowUUID.new(trigger_a.workflow_id)
        assert call_1.kwargs["trigger_chain"] == [
            table_trigger_id,
            trigger_a.trigger_id,
        ]

        # [A, table] -> case update + status change -> skips A, fires B with
        # [A, table, B].
        resp_2 = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=trigger_b.workflow_id,
            wf_exec_id=generate_exec_id(WorkflowUUID.new(trigger_b.workflow_id)),
            trigger_chain=[trigger_a.trigger_id, table_trigger_id],
            body={
                "summary": "Updated after table hop",
                "status": CaseStatus.IN_PROGRESS.value,
            },
            monkeypatch=monkeypatch,
        )
        assert resp_2.status_code == 200, resp_2.text
        await _dispatch_rows()

        assert starts.workflow.await_count == 2
        call_2 = starts.workflow.await_args_list[1]
        assert call_2.kwargs["wf_id"] == WorkflowUUID.new(trigger_b.workflow_id)
        assert call_2.kwargs["trigger_chain"] == [
            trigger_a.trigger_id,
            table_trigger_id,
            trigger_b.trigger_id,
        ]
        assert await _outbox_count(session) == 0

    async def test_chain_at_max_depth_fires_nothing(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """At TRIGGER_CHAIN_MAX_LENGTH, enqueue drops the event (single and
        batch) and dispatch also skips any row that arrives with a full chain."""
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None
        full_chain = [uuid.uuid4() for _ in range(TRIGGER_CHAIN_MAX_LENGTH)]

        # 1. Single update through the internal router -> dropped at enqueue.
        response = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=trigger.workflow_id,
            wf_exec_id=generate_exec_id(WorkflowUUID.new(trigger.workflow_id)),
            trigger_chain=full_chain,
            body={"summary": "Updated at max chain depth"},
            monkeypatch=monkeypatch,
        )
        assert response.status_code == 200, response.text
        assert await _outbox_count(session) == 0

        # 2. Batch create_events at max depth -> dropped at enqueue.
        token = ctx_trigger_chain.set(tuple(full_chain))
        try:
            await CaseEventsService(session=session, role=svc_role).create_events(
                [(test_case, UpdatedEvent(field="summary", old="a", new="b"))]
            )
        finally:
            ctx_trigger_chain.reset(token)
        await session.commit()
        assert await _outbox_count(session) == 0

        # 3. A row reaching dispatch with a full (or over-limit) chain fires
        # nothing and is cleaned up.
        event = await CaseEventsService(session=session, role=svc_role).create_event(
            test_case,
            UpdatedEvent(field="summary", old="b", new="c"),
            publish_case_trigger=False,
        )
        session.add(
            CaseTriggerOutbox(
                workspace_id=test_case.workspace_id,
                case_id=test_case.id,
                event_id=event.id,
                extras={
                    "trigger_chain": [str(tid) for tid in [*full_chain, uuid.uuid4()]]
                },
            )
        )
        await session.commit()

        await _dispatch_rows()

        starts.workflow.assert_not_awaited()
        starts.agent.assert_not_awaited()
        assert await _outbox_count(session) == 0

    async def test_non_case_triggered_workflow_action_updating_case_still_fires(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An action from a run not started by a case trigger (empty chain)
        still enqueues and dispatches case triggers through the internal router."""
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.workflow_id is not None and trigger.trigger_id is not None

        response = await _patch_case_as_executor(
            session,
            role=svc_role,
            case_id=test_case.id,
            workflow_id=trigger.workflow_id,
            wf_exec_id=generate_exec_id(WorkflowUUID.new(trigger.workflow_id)),
            trigger_chain=(),
            body={"summary": "Updated by manual workflow"},
            monkeypatch=monkeypatch,
        )

        assert response.status_code == 200, response.text
        assert await _outbox_count(session) == 1
        await _dispatch_rows()
        [call] = starts.workflow.await_args_list
        assert call.kwargs["trigger_chain"] == [trigger.trigger_id]
        assert await _outbox_count(session) == 0

    @pytest.mark.parametrize(
        "bad_extras",
        [
            {"trigger_chain": ["not-a-uuid"]},
            {"workflow_id": "not-a-uuid", "trigger_chain": "not-a-list"},
        ],
    )
    async def test_invalid_persisted_trigger_chain_fails_closed(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
        bad_extras: dict[str, Any],
    ) -> None:
        """Corrupt trigger_chain metadata in CaseTriggerOutbox.extras fails
        closed (skips configured triggers and deletes the row) instead of
        falling back to an unguarded empty chain."""
        await _add_case_trigger(session, svc_role)
        event = await CaseEventsService(session=session, role=svc_role).create_event(
            test_case,
            UpdatedEvent(field="summary", old="a", new="b"),
            publish_case_trigger=False,
        )
        session.add(
            CaseTriggerOutbox(
                workspace_id=test_case.workspace_id,
                case_id=test_case.id,
                event_id=event.id,
                extras=bad_extras,
            )
        )
        await session.commit()

        await _dispatch_rows()

        starts.workflow.assert_not_awaited()
        starts.agent.assert_not_awaited()
        assert await _outbox_count(session) == 0

    async def test_malformed_comment_extras_salvages_valid_trigger_chain(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        entitlements: _Entitlements,
        starts: _Starts,
    ) -> None:
        """If comment workflow fields are invalid but trigger_chain is valid,
        the chain is still enforced for configured triggers."""
        trigger_a = await _add_case_trigger(session, svc_role)
        trigger_b = await _add_case_trigger(session, svc_role)
        assert trigger_a.trigger_id is not None and trigger_b.trigger_id is not None
        assert trigger_b.workflow_id is not None
        event = await CaseEventsService(session=session, role=svc_role).create_event(
            test_case,
            UpdatedEvent(field="summary", old="a", new="b"),
            publish_case_trigger=False,
        )
        session.add(
            CaseTriggerOutbox(
                workspace_id=test_case.workspace_id,
                case_id=test_case.id,
                event_id=event.id,
                extras={
                    "workflow_id": "not-a-uuid",
                    "trigger_chain": [str(trigger_a.trigger_id)],
                },
            )
        )
        await session.commit()

        await _dispatch_rows()

        [call] = starts.workflow.await_args_list
        assert call.kwargs["wf_id"] == WorkflowUUID.new(trigger_b.workflow_id)
        assert call.kwargs["trigger_chain"] == [
            trigger_a.trigger_id,
            trigger_b.trigger_id,
        ]
        assert await _outbox_count(session) == 0


# ----- Managing targets and case triggers with no workflow of their own -----


def _bind(workflow_id: uuid.UUID) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow_id)
        )
    )


def _standalone(**config: Any) -> TriggerCreate:
    return TriggerCreate(
        name="Case triage",
        config=CaseEventTriggerConfig(kind=TriggerKind.CASE_TRIGGER, **config),
    )


class TestManage:
    async def test_adding_a_target_needs_trigger_targets(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.trigger_id is not None
        trigger_id, own = trigger.trigger_id, trigger.workflow_id
        other = await _add_workflow(session, svc_role)
        await session.commit()
        triggers = TriggersService(session, svc_role)

        with pytest.raises(EntitlementRequired) as e:
            await triggers.create_binding(trigger_id, _bind(other))
        assert e.value.entitlement == Entitlement.TRIGGER_TARGETS.value

        entitlements.trigger_targets = True
        await triggers.create_binding(trigger_id, _bind(other))
        read = await triggers.get_trigger(trigger_id)
        assert {b.target_id for b in read.bindings} == {own, other}

    async def test_creating_one_with_no_workflow_needs_trigger_targets(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        triggers = TriggersService(session, svc_role)
        with pytest.raises(EntitlementRequired) as e:
            await triggers.create_trigger(_standalone(event_types=["case_updated"]))
        assert e.value.entitlement == Entitlement.TRIGGER_TARGETS.value
        assert (await session.scalars(select(CaseTrigger.id))).all() == []

    async def test_one_with_no_workflow_is_made_changed_and_deleted_in_the_tab(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        entitlements.trigger_targets = True
        triggers = TriggersService(session, svc_role)
        created = await triggers.create_trigger(
            _standalone(event_types=["case_updated"])
        )
        trigger_id = created.id
        read = await triggers.get_trigger(trigger_id)
        assert isinstance(read.config, CaseEventTriggerConfigRead)
        assert read.config.workflow_id is None
        assert read.config.event_types == ["case_updated"]
        assert read.bindings == []
        assert read.status == TriggerStatus.OFFLINE

        preset_id = await _add_preset(session, svc_role)
        await session.commit()
        await triggers.create_binding(
            trigger_id,
            TriggerBindingCreate(
                target=AgentBindingTarget(
                    type=TriggerTargetType.AGENT,
                    agent_preset_id=preset_id,
                    instruction="Triage",
                )
            ),
        )
        await triggers.update_trigger(
            trigger_id,
            TriggerUpdate(
                name="Renamed",
                status=TriggerStatus.ONLINE,
                config=CaseEventTriggerConfig(
                    kind=TriggerKind.CASE_TRIGGER,
                    event_types=[CaseEventType.CASE_CLOSED],
                ),
            ),
        )
        read = await triggers.get_trigger(trigger_id)
        assert read.name == "Renamed"
        assert read.status == TriggerStatus.ONLINE
        assert isinstance(read.config, CaseEventTriggerConfigRead)
        assert read.config.event_types == ["case_closed"]
        case_trigger = await session.scalar(
            select(CaseTrigger)
            .where(CaseTrigger.trigger_id == trigger_id)
            .execution_options(populate_existing=True)
        )
        assert case_trigger is not None and case_trigger.status == "online"

        # It cannot gain a workflow.
        other = await _add_workflow(session, svc_role)
        await session.commit()
        with pytest.raises(TriggerError) as e:
            await triggers.update_trigger(
                trigger_id,
                TriggerUpdate(
                    config=CaseEventTriggerConfig(
                        kind=TriggerKind.CASE_TRIGGER,
                        workflow_id=WorkflowUUID.new(other),
                    )
                ),
            )
        assert e.value.code is TriggerErrorCode.INVALID

        await triggers.delete_trigger(trigger_id)
        assert (
            await session.scalar(
                select(CaseTrigger.id).where(CaseTrigger.id == case_trigger.id)
            )
            is None
        )
        assert (
            await session.scalar(select(Trigger.id).where(Trigger.id == trigger_id))
            is None
        )

    async def test_online_without_events_or_entitlement_is_refused(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        entitlements.trigger_targets = True
        triggers = TriggersService(session, svc_role)
        with pytest.raises(TriggerError) as e:
            await triggers.create_trigger(
                TriggerCreate(
                    name="No events",
                    status=TriggerStatus.ONLINE,
                    config=CaseEventTriggerConfig(kind=TriggerKind.CASE_TRIGGER),
                )
            )
        assert e.value.code is TriggerErrorCode.INVALID

        created = await triggers.create_trigger(
            _standalone(event_types=["case_updated"])
        )
        trigger_id = created.id
        entitlements.trigger_targets = False
        with pytest.raises(EntitlementRequired):
            await triggers.update_trigger(
                trigger_id, TriggerUpdate(status=TriggerStatus.ONLINE)
            )
        # Turning it off, renaming and deleting stay allowed.
        await triggers.update_trigger(trigger_id, TriggerUpdate(name="Kept"))
        await triggers.delete_trigger(trigger_id)

    async def test_own_workflow_trigger_cannot_lose_or_change_its_workflow(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        """An update that leaves out ``workflow_id`` keeps it; one that names
        another workflow, or none, is refused."""
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.trigger_id is not None and trigger.workflow_id is not None
        trigger_id, own = trigger.trigger_id, trigger.workflow_id
        triggers = TriggersService(session, svc_role)
        with patch(
            "tracecat.workflow.case_triggers.service.CaseTriggersService."
            "_ensure_workflow_has_runnable_definition",
            AsyncMock(),
        ):
            await triggers.update_trigger(
                trigger_id,
                TriggerUpdate(
                    config=CaseEventTriggerConfig(
                        kind=TriggerKind.CASE_TRIGGER,
                        event_types=[CaseEventType.CASE_CLOSED],
                    )
                ),
            )
        for workflow_id in (None, WorkflowUUID.new(uuid.uuid4())):
            with pytest.raises(TriggerError) as e:
                await triggers.update_trigger(
                    trigger_id,
                    TriggerUpdate(
                        config=CaseEventTriggerConfig(
                            kind=TriggerKind.CASE_TRIGGER, workflow_id=workflow_id
                        )
                    ),
                )
            assert e.value.code is TriggerErrorCode.INVALID
        read = await triggers.get_trigger(trigger_id)
        assert isinstance(read.config, CaseEventTriggerConfigRead)
        assert read.config.workflow_id == own
        assert read.config.event_types == ["case_closed"]


class TestScopes:
    async def test_a_live_target_needs_case_read(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        """A target gets the case's content, so binding one needs case:read."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.trigger_id is not None and svc_role.scopes is not None
        trigger_id = trigger.trigger_id
        other = await _add_workflow(session, svc_role)
        await session.commit()
        # ``case:update`` implies ``case:read``.
        no_case_read = svc_role.model_copy(
            update={"scopes": svc_role.scopes - {"case:read", "case:update"}}
        )

        with pytest.raises(ScopeDeniedError):
            await TriggersService(session, no_case_read).create_binding(
                trigger_id, _bind(other)
            )
        await session.rollback()
        await TriggersService(session, svc_role).create_binding(
            trigger_id, _bind(other)
        )

    async def test_workflow_page_cannot_put_an_agent_target_live_without_its_scope(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        """Turning a case trigger on from the workflow page makes its other
        targets live, so it needs the right to run them, as the Triggers tab
        does."""
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        await _bind_agent(session, svc_role, trigger)
        assert trigger.workflow_id is not None and svc_role.scopes is not None
        workflow_id = WorkflowUUID.new(trigger.workflow_id)
        trigger.status = "offline"
        await session.commit()
        no_agent_execute = svc_role.model_copy(
            update={"scopes": svc_role.scopes - {"agent:execute"}}
        )
        online = CaseTriggerUpdate(status="online")

        with (
            patch.object(
                CaseTriggersService,
                "_ensure_workflow_has_runnable_definition",
                AsyncMock(),
            ),
        ):
            with pytest.raises(ScopeDeniedError):
                await CaseTriggersService(
                    session, no_agent_execute
                ).update_case_trigger(workflow_id, online)
            await session.rollback()
            # Taking it offline needs nothing more.
            await CaseTriggersService(session, no_agent_execute).update_case_trigger(
                workflow_id, CaseTriggerUpdate(status="offline")
            )
            await CaseTriggersService(session, svc_role).update_case_trigger(
                workflow_id, online
            )


class TestActivationScopes:
    """Putting extra targets to work by turning the trigger on, or widening
    what it matches, needs what binding them needs: ``case:read`` too."""

    @staticmethod
    def _without_case_read(role: Role) -> Role:
        assert role.scopes is not None
        # ``case:update`` implies ``case:read``.
        return role.model_copy(
            update={"scopes": role.scopes - {"case:read", "case:update"}}
        )

    async def test_turning_on_in_the_tab_needs_case_read_for_extra_targets(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role)
        await _bind_agent(session, svc_role, trigger)
        assert trigger.trigger_id is not None
        trigger_id = trigger.trigger_id
        trigger.status = "offline"
        await session.commit()
        online = TriggerUpdate(status=TriggerStatus.ONLINE)

        with patch.object(
            CaseTriggersService,
            "_ensure_workflow_has_runnable_definition",
            AsyncMock(),
        ):
            with pytest.raises(ScopeDeniedError):
                await TriggersService(
                    session, self._without_case_read(svc_role)
                ).update_trigger(trigger_id, online)
            await session.rollback()
            await TriggersService(session, svc_role).update_trigger(trigger_id, online)

    async def test_own_workflow_only_needs_no_case_read(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        """Unchanged: a trigger that starts only its own workflow is turned
        on with the scopes it always needed."""
        trigger = await _add_case_trigger(session, svc_role)
        assert trigger.trigger_id is not None
        trigger_id = trigger.trigger_id
        trigger.status = "offline"
        await session.commit()

        with patch.object(
            CaseTriggersService,
            "_ensure_workflow_has_runnable_definition",
            AsyncMock(),
        ):
            await TriggersService(
                session, self._without_case_read(svc_role)
            ).update_trigger(trigger_id, TriggerUpdate(status=TriggerStatus.ONLINE))

    async def test_without_the_entitlement_extra_targets_need_nothing(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        """After a downgrade the extra targets do not run, so turning the
        trigger on needs only what its own workflow needs."""
        trigger = await _add_case_trigger(session, svc_role)
        await _bind_agent(session, svc_role, trigger)
        assert trigger.workflow_id is not None and svc_role.scopes is not None
        workflow_id = WorkflowUUID.new(trigger.workflow_id)
        trigger.status = "offline"
        await session.commit()
        limited = self._without_case_read(svc_role)
        assert limited.scopes is not None
        no_agent = limited.model_copy(
            update={"scopes": limited.scopes - {"agent:execute"}}
        )

        with patch.object(
            CaseTriggersService,
            "_ensure_workflow_has_runnable_definition",
            AsyncMock(),
        ):
            await CaseTriggersService(session, no_agent).update_case_trigger(
                workflow_id, CaseTriggerUpdate(status="online")
            )

    async def test_widening_a_live_standalone_trigger_needs_case_read(
        self,
        session: AsyncSession,
        svc_role: Role,
        entitlements: _Entitlements,
    ) -> None:
        entitlements.trigger_targets = True
        trigger = await _add_case_trigger(session, svc_role, own_workflow=False)
        await _bind_agent(session, svc_role, trigger)
        assert trigger.trigger_id is not None
        trigger_id = trigger.trigger_id
        widen = TriggerUpdate(
            config=CaseEventTriggerConfig(
                kind=TriggerKind.CASE_TRIGGER,
                event_types=[CaseEventType.CASE_UPDATED, CaseEventType.FIELDS_CHANGED],
            )
        )

        with pytest.raises(ScopeDeniedError):
            await TriggersService(
                session, self._without_case_read(svc_role)
            ).update_trigger(trigger_id, widen)
        await session.rollback()
        # Renaming and turning it off stay open.
        await TriggersService(
            session, self._without_case_read(svc_role)
        ).update_trigger(
            trigger_id, TriggerUpdate(name="Renamed", status=TriggerStatus.OFFLINE)
        )
        await TriggersService(session, svc_role).update_trigger(trigger_id, widen)


def test_agent_session_id_is_fixed_per_binding_and_event() -> None:
    """An agent target's session is derived from the binding and event, so a
    repeat finds the session the first start made."""
    binding_id, event_id = uuid.uuid4(), uuid.uuid4()
    assert trigger_run_uuid(binding_id, str(event_id)) == trigger_run_uuid(
        binding_id, str(event_id)
    )
    assert trigger_run_uuid(binding_id, str(event_id)) != trigger_run_uuid(
        binding_id, str(uuid.uuid4())
    )
