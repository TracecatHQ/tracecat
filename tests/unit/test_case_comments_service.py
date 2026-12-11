import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from claude_agent_sdk.types import UserMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.service import AgentSessionService
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES, EDITOR_SCOPES, SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.agent_invocations.completion import (
    CaseCommentAgentInvocationCompletionService,
)
from tracecat.cases.agent_invocations.dispatcher import (
    CaseCommentAgentInvocationDispatcher,
)
from tracecat.cases.agent_invocations.service import (
    CaseCommentAgentInvocationService,
)
from tracecat.cases.enums import (
    CaseAgentSessionInteractionOperation,
    CaseCommentAgentInvocationStatus,
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    MentionTargetType,
)
from tracecat.cases.schemas import (
    CaseCommentCreate,
    CaseCommentUpdate,
    CaseCommentWorkflowStatus,
    CaseCreate,
)
from tracecat.cases.service import CaseCommentsService, CasesService
from tracecat.cases.triggers.types import CaseCommentWorkflowTrigger
from tracecat.db.models import (
    AgentPreset,
    AgentPresetVersion,
    AgentSession,
    Case,
    CaseAgentSessionInteraction,
    CaseComment,
    CaseCommentAgentInvocation,
    CaseCommentMention,
    CaseEvent,
    CaseTriggerOutbox,
    ResponseAction,
    User,
    Workflow,
)
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement

MISSING_AGENT_TARGET_ID = uuid.UUID("00000000-0000-4000-8000-000000000099")

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def stub_comment_agent_turns() -> Iterator[None]:
    with patch("tracecat.cases.service.invoke_comment_agent_turns_after_commit"):
        yield


@pytest.fixture(autouse=True)
def stub_case_addons_entitlement() -> Iterator[None]:
    with patch.object(
        CaseCommentsService,
        "has_entitlement",
        new=AsyncMock(return_value=True),
    ):
        yield


async def _load_case_events(
    session: AsyncSession, case_id: uuid.UUID
) -> list[CaseEvent]:
    result = await session.execute(
        select(CaseEvent)
        .where(CaseEvent.case_id == case_id)
        .order_by(CaseEvent.created_at, CaseEvent.surrogate_id)
    )
    return list(result.scalars().all())


async def _load_comment_mentions(
    session: AsyncSession,
    comment_id: uuid.UUID,
) -> list[CaseCommentMention]:
    result = await session.execute(
        select(CaseCommentMention)
        .where(CaseCommentMention.comment_id == comment_id)
        .order_by(CaseCommentMention.created_at, CaseCommentMention.surrogate_id)
    )
    return list(result.scalars().all())


async def _load_comment_invocations(
    session: AsyncSession,
    comment_id: uuid.UUID,
) -> list[CaseCommentAgentInvocation]:
    result = await session.execute(
        select(CaseCommentAgentInvocation)
        .join(
            CaseCommentMention,
            CaseCommentMention.id == CaseCommentAgentInvocation.mention_id,
        )
        .where(CaseCommentMention.comment_id == comment_id)
        .order_by(CaseCommentAgentInvocation.surrogate_id)
    )
    return list(result.scalars().all())


async def _create_agent_preset(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    deleted_at: datetime | None = None,
) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=workspace_id,
        name=name,
        slug=f"case-comment-mention-{name.lower().replace(' ', '-')}",
        model_name="gpt-4o-mini",
        model_provider="openai",
        deleted_at=deleted_at,
    )
    session.add(preset)
    await session.commit()
    await session.refresh(preset)
    return preset


def _mention_token(label: str, target_id: uuid.UUID) -> str:
    return f"[@{label}](mention://agent/{target_id})"


@pytest.fixture
def audit_event_calls(monkeypatch: pytest.MonkeyPatch) -> list[SimpleNamespace]:
    calls: list[SimpleNamespace] = []

    async def mock_create_event(
        self: AuditService,
        *,
        resource_type: str,
        action: str,
        resource_id: uuid.UUID | None = None,
        status: AuditEventStatus = AuditEventStatus.SUCCESS,
        data: dict[str, object] | None = None,
    ) -> None:
        del self
        calls.append(
            SimpleNamespace(
                resource_type=resource_type,
                action=action,
                resource_id=resource_id,
                status=status.value,
                data=data or {},
            )
        )

    monkeypatch.setattr(AuditService, "create_event", mock_create_event)
    return calls


@pytest.mark.anyio
async def test_service_initialization_requires_workspace(session: AsyncSession) -> None:
    """Test that service initialization requires a workspace ID."""
    # Create a role without workspace_id (but with organization_id to pass org check)
    role_without_workspace = Role(
        type="service",
        user_id=uuid.uuid4(),
        workspace_id=None,
        organization_id=uuid.uuid4(),
        service_id="tracecat-service",
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
    )

    # Attempt to create service without workspace should raise error
    with pytest.raises(TracecatAuthorizationError):
        CaseCommentsService(session=session, role=role_without_workspace)


@pytest.fixture
def test_comment_id() -> uuid.UUID:
    """Return a fixed test comment ID for testing."""
    return uuid.UUID("12345678-1234-5678-1234-567812345678")


@pytest.fixture
def test_user_id() -> uuid.UUID:
    """Return a fixed test user ID for testing."""
    return uuid.uuid4()


@pytest.fixture
async def case_comments_service(
    session: AsyncSession, svc_role: Role
) -> CaseCommentsService:
    """Create a case comments service instance for testing."""
    return CaseCommentsService(session=session, role=svc_role)


@pytest.fixture
async def test_case(session: AsyncSession, svc_role: Role) -> Case:
    """Create a test case for use in comments tests."""
    cases_service = CasesService(session=session, role=svc_role)

    case = await cases_service.create_case(
        CaseCreate(
            summary="Test Case for Comments",
            description="This is a test case for comment testing",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    return case


@pytest.fixture
async def workflow(session: AsyncSession, svc_role: Role) -> Workflow:
    """A published workflow (publishing sets ``version``)."""
    workflow = Workflow(
        title="Escalate case",
        description="Workflow-backed case comment test",
        status="online",
        version=1,
        alias="escalate_case",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.flush()
    # Comment commands may only run workflows that are response actions
    session.add(
        ResponseAction(
            workspace_id=svc_role.workspace_id, kind="workflow", workflow_id=workflow.id
        )
    )
    await session.commit()
    await session.refresh(workflow)
    return workflow


@pytest.fixture
async def draft_workflow(session: AsyncSession, svc_role: Role) -> Workflow:
    """A workflow that has never been published."""
    workflow = Workflow(
        title="Draft escalation",
        description="Unpublished workflow-backed case comment test",
        status="offline",
        version=None,
        alias="draft_escalation",
        workspace_id=svc_role.workspace_id,
    )
    session.add(workflow)
    await session.flush()
    # Comment commands may only run workflows that are response actions
    session.add(
        ResponseAction(
            workspace_id=svc_role.workspace_id, kind="workflow", workflow_id=workflow.id
        )
    )
    await session.commit()
    await session.refresh(workflow)
    return workflow


@pytest.fixture
def comment_create_params() -> CaseCommentCreate:
    """Sample comment creation parameters."""
    return CaseCommentCreate(
        content="This is a test comment",
        parent_id=None,
    )


@pytest.mark.anyio
class TestCaseCommentsService:
    async def test_create_and_get_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Test creating and retrieving a comment."""
        existing_audit_count = len(audit_event_calls)
        # Create comment
        created_comment = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        assert created_comment.content == comment_create_params.content
        assert created_comment.parent_id == comment_create_params.parent_id
        assert created_comment.case_id == test_case.id
        assert created_comment.user_id == case_comments_service.role.user_id
        assert created_comment.workspace_id == case_comments_service.workspace_id

        case_events = await _load_case_events(session, test_case.id)
        assert [event.type for event in case_events] == [
            CaseEventType.CASE_CREATED,
            CaseEventType.COMMENT_CREATED,
        ]
        assert case_events[-1].data["comment_id"] == str(created_comment.id)
        assert case_events[-1].data["parent_id"] is None
        assert case_events[-1].data["thread_root_id"] == str(created_comment.id)

        audit_events = audit_event_calls[existing_audit_count:]
        assert [event.status for event in audit_events] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.SUCCESS.value,
        ]
        assert all(event.resource_type == "case_comment" for event in audit_events)
        assert "content" not in audit_events[-1].data

        # Retrieve comment
        retrieved_comment = await case_comments_service.get_comment(created_comment.id)
        assert retrieved_comment is not None
        assert retrieved_comment.id == created_comment.id
        assert retrieved_comment.content == comment_create_params.content
        assert retrieved_comment.parent_id == comment_create_params.parent_id
        assert retrieved_comment.user_id == case_comments_service.role.user_id

    async def test_create_comment_persists_valid_agent_mention(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Response agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content=_mention_token("Response agent", preset.id)),
        )

        mentions = await _load_comment_mentions(session, comment.id)
        assert len(mentions) == 1
        mention = mentions[0]
        assert mention.case_id == test_case.id
        assert mention.comment_id == comment.id
        assert mention.target_type == MentionTargetType.AGENT
        assert mention.target_id == preset.id
        assert mention.label == "Response agent"

        [invocation] = await _load_comment_invocations(session, comment.id)
        assert invocation.mention_id == mention.id
        assert invocation.preset_name == preset.name
        assert invocation.preset_slug == preset.slug
        assert invocation.status == CaseCommentAgentInvocationStatus.PENDING.value
        assert invocation.session_id is None
        assert invocation.reply_comment_id is None
        assert invocation.error is None

        preset.name = "Renamed response agent"
        preset.slug = "renamed-response-agent"
        await session.commit()
        await session.refresh(invocation)
        assert invocation.preset_name == "Response agent"
        assert invocation.preset_slug == "case-comment-mention-response-agent"

        serialized_comment = next(
            item
            for item in await case_comments_service.list_comments(test_case)
            if item.id == comment.id
        )
        assert len(serialized_comment.mentions) == 1
        serialized_mention = serialized_comment.mentions[0]
        assert serialized_mention.target_id == preset.id
        assert serialized_mention.label == "Response agent"
        assert serialized_mention.invocation is not None
        assert serialized_mention.invocation.id == invocation.id
        assert serialized_mention.invocation.preset_name == "Response agent"
        assert (
            serialized_mention.invocation.preset_slug
            == "case-comment-mention-response-agent"
        )
        assert (
            serialized_mention.invocation.status
            == CaseCommentAgentInvocationStatus.PENDING
        )
        assert serialized_mention.invocation.session_id is None
        assert serialized_mention.invocation.error is None

        threads = await case_comments_service.list_comment_threads(test_case)
        assert len(threads) == 1
        assert threads[0].comment.mentions[0].target_id == preset.id
        assert threads[0].comment.mentions[0].invocation is not None

        thread = await case_comments_service.get_comment_thread(comment.id)
        assert thread is not None
        assert thread.comment.mentions[0].target_id == preset.id
        assert thread.comment.mentions[0].invocation is not None

    async def test_invocation_failure_is_persisted_on_linked_session(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Failing agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content=_mention_token("Failing agent", preset.id)),
        )
        [invocation] = await _load_comment_invocations(session, comment.id)
        agent_session = AgentSession(
            workspace_id=case_comments_service.workspace_id,
            entity_type="case",
            entity_id=test_case.id,
            agent_preset_id=preset.id,
        )
        session.add(agent_session)
        await session.flush()
        invocation.session_id = agent_session.id
        invocation_service = CaseCommentAgentInvocationService(
            session,
            case_comments_service.role,
        )
        assert await invocation_service.claim_pending(invocation.id) is not None
        failed = await invocation_service.mark_failed(
            invocation.id,
            {"kind": "preparation", "message": "configuration failed"},
        )
        await session.commit()

        assert failed is not None
        assert failed.error == {
            "kind": "preparation",
            "message": "configuration failed",
        }
        assert agent_session.last_error == "configuration failed"

    async def test_create_comment_agent_mention_is_inert_without_execute_scope(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            test_case.workspace_id,
            name="Scoped agent",
        )
        role = svc_role.model_copy(update={"scopes": frozenset({"case:update"})})
        service = CaseCommentsService(session=session, role=role)

        comment = await service.create_comment(
            test_case,
            CaseCommentCreate(content=_mention_token("Scoped agent", preset.id)),
        )

        [mention] = await _load_comment_mentions(session, comment.id)
        assert mention.target_id == preset.id
        assert await _load_comment_invocations(session, comment.id) == []

    @pytest.mark.parametrize(
        "missing_entitlement",
        [Entitlement.AGENT_ADDONS, Entitlement.CASE_ADDONS],
    )
    async def test_create_comment_agent_mention_is_inert_without_entitlements(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        missing_entitlement: Entitlement,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Entitled agent",
        )

        with patch.object(
            case_comments_service,
            "has_entitlement",
            new=AsyncMock(
                side_effect=lambda entitlement: entitlement is not missing_entitlement
            ),
        ):
            comment = await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(content=_mention_token("Entitled agent", preset.id)),
            )

        [mention] = await _load_comment_mentions(session, comment.id)
        assert mention.target_id == preset.id
        assert await _load_comment_invocations(session, comment.id) == []

    async def test_create_comment_persists_and_deduplicates_agent_mentions(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        first_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="First agent",
        )
        second_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Second agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=" ".join(
                    [
                        _mention_token("First label", first_preset.id),
                        _mention_token("Second agent", second_preset.id),
                        _mention_token("Duplicate label", first_preset.id),
                    ]
                )
            ),
        )

        mentions = await _load_comment_mentions(session, comment.id)
        assert len(mentions) == 2
        assert {(mention.target_id, mention.label) for mention in mentions} == {
            (first_preset.id, "First label"),
            (second_preset.id, "Second agent"),
        }
        invocations = await _load_comment_invocations(session, comment.id)
        assert {
            (invocation.preset_name, invocation.preset_slug)
            for invocation in invocations
        } == {
            (first_preset.name, first_preset.slug),
            (second_preset.name, second_preset.slug),
        }
        created = await CaseCommentAgentInvocationService(
            session=session, role=case_comments_service.role
        ).create_pending_for_comment(comment.id)
        assert created == []
        assert len(await _load_comment_invocations(session, comment.id)) == 2

        serialized = await case_comments_service.serialize_comment_with_mentions(
            comment
        )
        invocation_names = [
            mention.invocation.preset_name
            for mention in serialized.mentions
            if mention.invocation is not None
        ]
        assert invocation_names == [first_preset.name, second_preset.name]

    async def test_comment_reads_embed_terminal_agent_invocations(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        succeeded_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Succeeded agent",
        )
        failed_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Failed agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=" ".join(
                    [
                        _mention_token("Succeeded agent", succeeded_preset.id),
                        _mention_token("Failed agent", failed_preset.id),
                    ]
                )
            ),
        )
        invocations = await _load_comment_invocations(session, comment.id)
        invocations_by_name = {
            invocation.preset_name: invocation for invocation in invocations
        }
        succeeded = invocations_by_name["Succeeded agent"]
        failed = invocations_by_name["Failed agent"]
        succeeded_id = succeeded.id
        failed_id = failed.id
        invocation_service = CaseCommentAgentInvocationService(
            session,
            case_comments_service.role,
        )
        assert await invocation_service.claim_pending(succeeded_id) is not None
        assert await invocation_service.claim_pending(failed_id) is not None
        await session.commit()

        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Agent response", parent_id=comment.id),
        )
        assert (
            await invocation_service.mark_succeeded(succeeded_id, reply.id) is not None
        )
        assert (
            await invocation_service.mark_failed(
                failed_id,
                {"kind": "agent_turn", "message": "model unavailable"},
            )
            is not None
        )
        await session.commit()

        serialized = next(
            item
            for item in await case_comments_service.list_comments(test_case)
            if item.id == comment.id
        )
        invocation_data_by_name = {
            invocation_data.preset_name: invocation_data
            for mention in serialized.mentions
            if (invocation_data := mention.invocation) is not None
        }

        succeeded_data = invocation_data_by_name["Succeeded agent"]
        assert succeeded_data.id == succeeded_id
        assert succeeded_data.status == CaseCommentAgentInvocationStatus.SUCCEEDED
        assert succeeded_data.error is None

        failed_data = invocation_data_by_name["Failed agent"]
        assert failed_data.id == failed_id
        assert failed_data.status == CaseCommentAgentInvocationStatus.FAILED
        assert failed_data.error == {
            "kind": "agent_turn",
            "message": "model unavailable",
        }

    async def test_comment_reads_project_agent_attribution_across_surfaces(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        workflow: Workflow,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Attribution agent",
        )
        preset_name = preset.name
        preset_slug = preset.slug
        source = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content=_mention_token(preset_name, preset.id)),
        )
        [invocation] = await _load_comment_invocations(session, source.id)
        agent_session = AgentSession(
            workspace_id=case_comments_service.workspace_id,
            entity_type="case",
            entity_id=test_case.id,
            agent_preset_id=preset.id,
        )
        session.add(agent_session)
        await session.flush()
        invocation.session_id = agent_session.id
        invocation.status = CaseCommentAgentInvocationStatus.RUNNING.value
        await session.commit()

        completion = CaseCommentAgentInvocationCompletionService(
            session,
            case_comments_service.role,
        )
        reply = await completion.create_reply_and_mark_succeeded(
            agent_session.id,
            "Investigated the case",
        )
        assert reply is not None

        system_comment = CaseComment(
            workspace_id=case_comments_service.workspace_id,
            case_id=test_case.id,
            content="Automated case update",
            user_id=None,
        )
        workflow_comment = CaseComment(
            workspace_id=case_comments_service.workspace_id,
            case_id=test_case.id,
            content="Workflow case update",
            user_id=None,
            workflow_id=workflow.id,
            workflow_title=workflow.title,
            workflow_alias=workflow.alias,
            workflow_wf_exec_id="wf_test/exec_test",
            workflow_status=CaseCommentWorkflowStatus.RUNNING.value,
        )
        session.add_all([system_comment, workflow_comment])
        preset.name = "Renamed attribution agent"
        preset.slug = "renamed-attribution-agent"
        preset.deleted_at = datetime.now(UTC)
        await session.commit()

        flat_by_id = {
            comment.id: comment
            for comment in await case_comments_service.list_comments(test_case)
        }
        threads_by_id = {
            thread.comment.id: thread
            for thread in await case_comments_service.list_comment_threads(test_case)
        }
        source_thread = threads_by_id[source.id]
        single_thread = await case_comments_service.get_comment_thread(reply.id)
        assert single_thread == source_thread
        assert flat_by_id[source.id] == source_thread.comment
        assert flat_by_id[reply.id] == source_thread.replies[0]

        source_read = source_thread.comment
        assert source_read.agent is None
        assert len(source_read.mentions) == 1
        invocation_read = source_read.mentions[0].invocation
        assert invocation_read is not None
        assert invocation_read.id == invocation.id
        assert invocation_read.status == CaseCommentAgentInvocationStatus.SUCCEEDED
        assert invocation_read.session_id == agent_session.id
        assert invocation_read.preset_name == preset_name
        assert invocation_read.preset_slug == preset_slug

        reply_read = source_thread.replies[0]
        assert reply_read.id == reply.id
        assert reply_read.user is None
        assert reply_read.workflow is None
        assert reply_read.agent is not None
        assert reply_read.agent.invocation_id == invocation.id
        assert reply_read.agent.session_id == agent_session.id
        assert reply_read.agent.preset_name == preset_name
        assert reply_read.agent.preset_slug == preset_slug

        system_read = flat_by_id[system_comment.id]
        assert system_read.user is None
        assert system_read.workflow is None
        assert system_read.agent is None
        workflow_read = flat_by_id[workflow_comment.id]
        assert workflow_read.user is None
        assert workflow_read.workflow is not None
        assert workflow_read.agent is None

        await case_comments_service.delete_comment(source)
        tombstoned = await case_comments_service.get_comment_thread(source.id)
        assert tombstoned is not None
        assert tombstoned.comment.is_deleted is True
        assert tombstoned.comment.content == "Comment deleted"
        assert tombstoned.comment.mentions[0].invocation == invocation_read
        assert tombstoned.replies[0].agent == reply_read.agent

        await session.delete(reply)
        await session.flush()
        await session.delete(source)
        await session.commit()

    async def test_dispatch_and_prepare_pinned_isolated_session(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        assert case_comments_service.role.user_id is not None
        session.add(
            User(
                id=case_comments_service.role.user_id,
                email=f"agent-{uuid.uuid4()}@example.com",
                hashed_password="test-password",
                is_active=True,
                is_verified=True,
            )
        )
        await session.commit()
        preset = await _create_agent_preset(
            session, case_comments_service.workspace_id, name="Thread agent"
        )
        version = AgentPresetVersion(
            workspace_id=case_comments_service.workspace_id,
            preset_id=preset.id,
            version=1,
            instructions="Investigate the case.",
            model_name=preset.model_name,
            model_provider=preset.model_provider,
            actions=["core.http_request"],
        )
        session.add(version)
        await session.flush()
        preset.current_version_id = version.id
        await session.commit()

        root = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Root <context>")
        )
        prior = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Prior", parent_id=root.id)
        )
        prior.workflow_title = "Investigation workflow"
        await session.commit()
        invoking = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Thread agent", preset.id), parent_id=root.id
            ),
        )
        isolated = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content=_mention_token("Again", preset.id))
        )
        [invocation] = await _load_comment_invocations(session, invoking.id)
        [other] = await _load_comment_invocations(session, isolated.id)
        invocation_service = CaseCommentAgentInvocationService(
            session, case_comments_service.role
        )
        context = await invocation_service.load_thread_context(invocation.id)
        assert context is not None
        assert [entry.id for entry in context.entries] == [
            root.id,
            prior.id,
            invoking.id,
        ]
        assert context.entries[0].author_label.endswith("@example.com")
        assert context.entries[1].author_label == "Workflow: Investigation workflow"
        assert context.entries[2].author_label == context.entries[0].author_label
        assert await invocation_service.claim_pending(invocation.id) is not None
        assert await invocation_service.claim_pending(invocation.id) is None

        with (
            patch.object(
                AgentPresetService, "has_entitlement", AsyncMock(return_value=True)
            ),
            patch.object(
                AgentManagementService,
                "resolve_preset_provider_credentials",
                AsyncMock(
                    side_effect=lambda *_, catalog_id, **__: (
                        ResolvedProviderCredentials(
                            source=ProviderCredentialSource.WORKSPACE_SECRET,
                            values={"OPENAI_API_KEY": "test-key"},
                        ),
                        catalog_id,
                    )
                ),
            ),
        ):
            dispatcher = CaseCommentAgentInvocationDispatcher(
                session, case_comments_service.role
            )
            first = await dispatcher.create_or_get_agent_session(invocation.id)
            retry = await dispatcher.create_or_get_agent_session(invocation.id)
            assert first is not None and retry == first
            assert first.display_messages == ("@Thread agent",)
            assert first.prompt.startswith("<tracecat-model-context>\n")
            assert "Root &lt;context&gt;" in first.prompt
            assert "Workflow: Investigation workflow" in first.prompt
            assert 'invoking="true"' in first.prompt
            agent_session = await session.scalar(
                select(AgentSession).where(AgentSession.id == first.session_id)
            )
            assert agent_session is not None
            assert agent_session.agent_preset_version_id == version.id
            assert agent_session.title == "Thread agent"
            assert agent_session.channel_context == {"session_origin": "case_comment"}
            interaction = await session.scalar(
                select(CaseAgentSessionInteraction).where(
                    CaseAgentSessionInteraction.case_id == test_case.id,
                    CaseAgentSessionInteraction.agent_session_id == first.session_id,
                )
            )
            assert interaction is not None
            assert interaction.operation == CaseAgentSessionInteractionOperation.UPDATE

            session_service = AgentSessionService(session, case_comments_service.role)
            messages = await session_service.list_messages(first.session_id)
            assert [
                message.message.content
                for message in messages
                if isinstance(message.message, UserMessage)
            ] == list(first.display_messages)

            await session.refresh(other)
            assert other.session_id is None
            second = await dispatcher.create_or_get_agent_session(other.id)
            assert second is not None and second.session_id != first.session_id

            prepared = await session_service.prepare_new_turn(
                first.session_id, first.prompt
            )
            prepared_retry = await session_service.prepare_new_turn(
                first.session_id, first.prompt
            )
            assert (prepared.run_id, prepared.active_stream_id) == (
                prepared_retry.run_id,
                prepared_retry.active_stream_id,
            )
            assert prepared.config.actions == ["core.http_request"]

            generated_mention = _mention_token("Ignored", preset.id)
            completion = CaseCommentAgentInvocationCompletionService(
                session, case_comments_service.role
            )
            reply = await completion.create_reply_and_mark_succeeded(
                first.session_id,
                {"z": 2, "mention": generated_mention, "a": 1},
            )
            assert reply is not None
            assert reply.parent_id == root.id and reply.user_id is None
            assert reply.content == (
                f'{{\n  "a": 1,\n  "mention": "{generated_mention}",\n  "z": 2\n}}'
            )
            assert await _load_comment_mentions(session, reply.id) == []
            await session.refresh(invocation)
            assert invocation.status == CaseCommentAgentInvocationStatus.SUCCEEDED
            assert invocation.reply_comment_id == reply.id
            events = await _load_case_events(session, test_case.id)
            assert events[-1].type == CaseEventType.COMMENT_REPLY_CREATED
            assert events[-1].data["thread_root_id"] == str(root.id)
            assert events[-1].user_id is None

            retried = await completion.create_reply_and_mark_succeeded(
                first.session_id, "different output"
            )
            assert retried is not None and retried.id == reply.id
            assert (
                await completion.create_reply_and_mark_succeeded(
                    uuid.uuid4(), "unrelated"
                )
                is None
            )
            assert (
                await invocation_service.mark_failed(
                    invocation.id,
                    {"kind": "completion", "message": "late"},
                )
                is None
            )

    async def test_agent_thread_context_skips_deleted_replies(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session, case_comments_service.workspace_id, name="Context agent"
        )
        root = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Root")
        )
        deleted = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Secret", parent_id=root.id)
        )
        await case_comments_service.delete_comment(deleted)
        invoking = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Context agent", preset.id), parent_id=root.id
            ),
        )
        [invocation] = await _load_comment_invocations(session, invoking.id)

        context = await CaseCommentAgentInvocationService(
            session, case_comments_service.role
        ).load_thread_context(invocation.id)

        assert context is not None
        assert [entry.id for entry in context.entries] == [root.id, invoking.id]

    async def test_agent_thread_context_rejects_deleted_invoking_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session, case_comments_service.workspace_id, name="Deleted source agent"
        )
        mention = _mention_token("Deleted source agent", preset.id)
        root = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content=mention)
        )
        reply = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content=mention, parent_id=root.id)
        )
        invocation_service = CaseCommentAgentInvocationService(
            session, case_comments_service.role
        )

        # A deleted invoking reply is refused; its root's thread still loads.
        [reply_invocation] = await _load_comment_invocations(session, reply.id)
        await case_comments_service.delete_comment(reply)
        with pytest.raises(
            TracecatConflictError, match="Cannot run an agent on a deleted comment"
        ):
            await invocation_service.load_thread_context(reply_invocation.id)

        [root_invocation] = await _load_comment_invocations(session, root.id)
        assert await invocation_service.load_thread_context(root_invocation.id)
        await case_comments_service.delete_comment(root)
        with pytest.raises(
            TracecatConflictError, match="Cannot run an agent on a deleted comment"
        ):
            await invocation_service.load_thread_context(root_invocation.id)

    async def test_agent_completion_rejects_deleted_thread_root(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Deleted thread agent",
        )
        root = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Delete this thread"),
        )
        root_id = root.id
        invoking = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Deleted thread agent", preset.id),
                parent_id=root.id,
            ),
        )
        [invocation] = await _load_comment_invocations(session, invoking.id)
        agent_session = AgentSession(
            workspace_id=case_comments_service.workspace_id,
            entity_type="case",
            entity_id=test_case.id,
            agent_preset_id=preset.id,
        )
        session.add(agent_session)
        await session.flush()
        session_id = agent_session.id
        invocation.session_id = session_id
        invocation.status = CaseCommentAgentInvocationStatus.RUNNING.value
        await session.commit()

        await case_comments_service.delete_comment(root)
        completion = CaseCommentAgentInvocationCompletionService(
            session,
            case_comments_service.role,
        )
        with pytest.raises(
            TracecatConflictError,
            match="Cannot reply to a deleted comment thread",
        ):
            await completion.create_reply_and_mark_succeeded(
                session_id,
                "late agent output",
            )

        await session.rollback()
        await session.refresh(invocation)
        assert invocation.status == CaseCommentAgentInvocationStatus.RUNNING.value
        assert invocation.reply_comment_id is None
        replies = await session.scalars(
            select(CaseComment).where(CaseComment.parent_id == root_id)
        )
        assert [reply.id for reply in replies] == [invoking.id]

    async def test_agent_completion_rejects_deleted_invoking_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Deleted invoker agent",
        )
        invoking = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Deleted invoker agent", preset.id)
            ),
        )
        invoking_id = invoking.id
        [invocation] = await _load_comment_invocations(session, invoking.id)
        agent_session = AgentSession(
            workspace_id=case_comments_service.workspace_id,
            entity_type="case",
            entity_id=test_case.id,
            agent_preset_id=preset.id,
        )
        session.add(agent_session)
        await session.flush()
        session_id = agent_session.id
        invocation.session_id = session_id
        invocation.status = CaseCommentAgentInvocationStatus.RUNNING.value
        await session.commit()

        await case_comments_service.delete_comment(invoking)
        completion = CaseCommentAgentInvocationCompletionService(
            session,
            case_comments_service.role,
        )
        with pytest.raises(
            TracecatConflictError,
            match="Cannot reply to a deleted comment$",
        ):
            await completion.create_reply_and_mark_succeeded(
                session_id,
                "late agent output",
            )

        await session.rollback()
        replies = await session.scalars(
            select(CaseComment).where(CaseComment.parent_id == invoking_id)
        )
        assert list(replies) == []

    async def test_create_comment_skips_missing_and_deleted_agent_mentions(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        deleted_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Deleted agent",
            deleted_at=datetime.now(UTC),
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=" ".join(
                    [
                        _mention_token("Missing agent", MISSING_AGENT_TARGET_ID),
                        _mention_token("Deleted agent", deleted_preset.id),
                    ]
                )
            ),
        )

        assert await _load_comment_mentions(session, comment.id) == []
        assert await _load_comment_invocations(session, comment.id) == []

    async def test_invocation_failure_rolls_back_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Rollback agent",
        )
        content = _mention_token("Rollback agent", preset.id)

        with (
            patch.object(
                CaseCommentAgentInvocationService,
                "create_pending_for_comment",
                new=AsyncMock(side_effect=RuntimeError("materialization failed")),
            ),
            pytest.raises(RuntimeError, match="materialization failed"),
        ):
            await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(content=content),
            )

        await session.rollback()
        persisted = await session.scalar(
            select(CaseComment).where(
                CaseComment.workspace_id == case_comments_service.workspace_id,
                CaseComment.content == content,
            )
        )
        assert persisted is None

    async def test_update_comment_does_not_change_mentions(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        original_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Original agent",
        )
        replacement_preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Replacement agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Original agent", original_preset.id)
            ),
        )
        before = [
            (
                mention.id,
                mention.target_type,
                mention.target_id,
                mention.label,
                mention.created_at,
            )
            for mention in await _load_comment_mentions(session, comment.id)
        ]

        await case_comments_service.update_comment(
            comment,
            CaseCommentUpdate(
                content=_mention_token("Replacement agent", replacement_preset.id)
            ),
        )

        after = [
            (
                mention.id,
                mention.target_type,
                mention.target_id,
                mention.label,
                mention.created_at,
            )
            for mention in await _load_comment_mentions(session, comment.id)
        ]
        assert after == before

    async def test_delete_comment_keeps_mentions(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Temporary agent",
        )
        comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content=_mention_token("Temporary agent", preset.id)),
        )
        assert len(await _load_comment_mentions(session, comment.id)) == 1

        await case_comments_service.delete_comment(comment)

        assert len(await _load_comment_mentions(session, comment.id)) == 1

    async def test_create_workflow_backed_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        workflow: Workflow,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        existing_audit_count = len(audit_event_calls)
        workflow_ref = WorkflowUUID.new(workflow.id)

        created_comment = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content="Run this workflow",
                workflow_id=workflow_ref,
            ),
        )

        assert created_comment.workflow_id == workflow.id
        assert created_comment.workflow_title == workflow.title
        assert created_comment.workflow_alias == workflow.alias
        assert created_comment.workflow_wf_exec_id is not None
        assert (
            created_comment.workflow_status == CaseCommentWorkflowStatus.RUNNING.value
        )

        serialized = case_comments_service.serialize_comment(created_comment)
        assert serialized.workflow is not None
        assert serialized.workflow.workflow_id == workflow.id
        assert serialized.workflow.title == workflow.title
        assert serialized.workflow.alias == workflow.alias
        assert serialized.workflow.wf_exec_id == created_comment.workflow_wf_exec_id
        assert serialized.workflow.status == CaseCommentWorkflowStatus.RUNNING

        audit_events = audit_event_calls[existing_audit_count:]
        comment_audits = [
            event for event in audit_events if event.resource_type == "case_comment"
        ]
        workflow_audits = [
            event
            for event in audit_events
            if event.resource_type == "workflow_execution"
        ]
        assert [event.status for event in comment_audits[-2:]] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.SUCCESS.value,
        ]
        assert [event.status for event in workflow_audits] == [
            AuditEventStatus.ATTEMPT.value
        ]
        assert workflow_audits[0].data["workflow_id"] == str(workflow.id)
        assert workflow_audits[0].data["comment_id"] == str(created_comment.id)
        assert (
            workflow_audits[0].data["wf_exec_id"] == created_comment.workflow_wf_exec_id
        )
        assert "workflow_alias" not in workflow_audits[0].data
        assert all("content" not in event.data for event in comment_audits)

        await session.delete(workflow)
        await session.commit()

        persisted_comment = await case_comments_service.get_comment(created_comment.id)
        assert persisted_comment is not None
        assert persisted_comment.workflow_id == workflow.id

        serialized_after_delete = case_comments_service.serialize_comment(
            persisted_comment
        )
        assert serialized_after_delete.workflow is not None
        assert serialized_after_delete.workflow.workflow_id == workflow.id
        assert serialized_after_delete.workflow.title == workflow.title
        assert serialized_after_delete.workflow.alias == workflow.alias

    async def test_serialize_comment_preserves_workflow_snapshots_without_workflow_id(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
    ) -> None:
        now = datetime.now(UTC)
        comment = CaseComment(
            id=uuid.uuid4(),
            workspace_id=case_comments_service.workspace_id,
            case_id=test_case.id,
            content="Run this workflow",
            parent_id=None,
            user_id=case_comments_service.role.user_id,
            workflow_id=None,
            workflow_title="Escalate case",
            workflow_alias="escalate_case",
            workflow_wf_exec_id="wf_123/exec_456",
            workflow_status=CaseCommentWorkflowStatus.RUNNING.value,
            created_at=now,
            updated_at=now,
        )

        serialized = case_comments_service.serialize_comment(comment)

        assert serialized.workflow is not None
        assert serialized.workflow.workflow_id is None
        assert serialized.workflow.title == "Escalate case"
        assert serialized.workflow.alias == "escalate_case"
        assert serialized.workflow.wf_exec_id == "wf_123/exec_456"
        assert serialized.workflow.status == CaseCommentWorkflowStatus.RUNNING

    @pytest.mark.parametrize("reply", [False, True])
    async def test_create_workflow_backed_comment_writes_outbox_row(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        workflow: Workflow,
        reply: bool,
    ) -> None:
        """The picked workflow commits with the comment, as one outbox row.

        The row is written even without an online case trigger, and nothing is
        published after commit, so a crash after the commit cannot lose it.
        """
        parent_id = None
        if reply:
            parent_comment = await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(content="Parent comment"),
            )
            parent_id = parent_comment.id
        callbacks: list[object] = []

        with patch("tracecat.cases.service.AfterCommitQueue.of") as queue_of_mock:
            queue_of_mock.return_value.add.side_effect = callbacks.append
            created_comment = await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(
                    content="Run this workflow",
                    parent_id=parent_id,
                    workflow_id=WorkflowUUID.new(workflow.id),
                ),
            )

        # No trigger work runs after commit.
        assert callbacks == []
        rows = (
            await session.scalars(
                select(CaseTriggerOutbox).where(
                    CaseTriggerOutbox.case_id == test_case.id,
                    CaseTriggerOutbox.extras.is_not(None),
                )
            )
        ).all()
        assert len(rows) == 1
        row = rows[0]
        event = await session.scalar(
            select(CaseEvent).where(CaseEvent.id == row.event_id)
        )
        assert event is not None
        assert event.data["comment_id"] == str(created_comment.id)
        assert created_comment.workflow_wf_exec_id is not None
        trigger = CaseCommentWorkflowTrigger.model_validate(row.extras)
        response_action_id = await session.scalar(
            select(ResponseAction.id).where(
                ResponseAction.workspace_id == test_case.workspace_id,
                ResponseAction.workflow_id == workflow.id,
            )
        )
        assert response_action_id is not None
        assert trigger == CaseCommentWorkflowTrigger(
            workflow_id=workflow.id,
            case_activity_response_action_id=response_action_id,
            wf_exec_id=created_comment.workflow_wf_exec_id,
            comment_id=created_comment.id,
            parent_id=parent_id,
            comment="Run this workflow",
            triggered_by_type=case_comments_service.role.type,
            triggered_by_user_id=case_comments_service.role.user_id,
            triggered_by_service_id=case_comments_service.role.service_id,
        )
        assert created_comment.workflow_status == (
            CaseCommentWorkflowStatus.RUNNING.value
        )

    async def test_create_workflow_backed_comment_rejects_draft_workflow(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        draft_workflow: Workflow,
    ) -> None:
        with pytest.raises(TracecatValidationError, match="not published"):
            await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(
                    content="Run this workflow",
                    workflow_id=WorkflowUUID.new(draft_workflow.id),
                ),
            )

        result = await session.execute(
            select(CaseComment).where(CaseComment.case_id == test_case.id)
        )
        assert result.scalars().all() == []

    async def test_create_workflow_backed_comment_requires_case_addons(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
        workflow: Workflow,
    ) -> None:
        with patch.object(
            case_comments_service,
            "has_entitlement",
            new=AsyncMock(return_value=False),
        ):
            with pytest.raises(EntitlementRequired, match="case_addons"):
                await case_comments_service.create_comment(
                    test_case,
                    CaseCommentCreate(
                        content="Run this workflow",
                        workflow_id=WorkflowUUID.new(workflow.id),
                    ),
                )

    async def test_create_workflow_backed_comment_requires_workflow_execute_scope(
        self,
        session: AsyncSession,
        test_case: Case,
        workflow: Workflow,
        svc_role: Role,
    ) -> None:
        role = svc_role.model_copy(update={"scopes": frozenset({"case:update"})})
        service = CaseCommentsService(session=session, role=role)

        with pytest.raises(ScopeDeniedError) as exc_info:
            await service.create_comment(
                test_case,
                CaseCommentCreate(
                    content="Run this workflow",
                    workflow_id=WorkflowUUID.new(workflow.id),
                ),
            )

        assert exc_info.value.missing_scopes == ["workflow:execute"]

    async def test_list_comments(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Test listing comments."""
        existing_audit_count = len(audit_event_calls)
        # Create two comments
        comment1 = await case_comments_service.create_comment(
            test_case, comment_create_params
        )

        # Create a second comment with different content
        comment2 = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content="This is another test comment",
                parent_id=None,
            ),
        )

        # Create a reply to the first comment
        comment3 = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content="This is a reply to the first comment",
                parent_id=comment1.id,
            ),
        )

        # List all comments
        comments = await case_comments_service.list_comments(test_case)
        assert len(comments) == 3

        # Check that all our comments are in the list
        comment_ids = {comment.id for comment in comments}
        assert comment1.id in comment_ids
        assert comment2.id in comment_ids
        assert comment3.id in comment_ids

        # Check parent-child relationship
        for comment in comments:
            if comment.id == comment3.id:
                assert comment.parent_id == comment1.id

        case_events = await _load_case_events(session, test_case.id)
        event_counts = Counter(event.type for event in case_events)
        assert event_counts[CaseEventType.COMMENT_CREATED] == 2
        assert event_counts[CaseEventType.COMMENT_REPLY_CREATED] == 1

        audit_events = audit_event_calls[existing_audit_count:]
        audit_counts = Counter(event.status for event in audit_events)
        assert audit_counts[AuditEventStatus.ATTEMPT.value] == 3
        assert audit_counts[AuditEventStatus.SUCCESS.value] == 3
        reply_audit = next(
            event
            for event in audit_events
            if event.data["parent_id"] == str(comment1.id)
        )
        assert reply_audit.data["is_reply"] is True
        assert reply_audit.data["thread_root_id"] == str(comment1.id)

    async def test_list_comment_threads(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
    ) -> None:
        """Test listing threaded comments."""
        parent = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content="Thread reply",
                parent_id=parent.id,
            ),
        )

        threads = await case_comments_service.list_comment_threads(test_case)

        assert len(threads) == 1
        thread = threads[0]
        assert thread.comment.id == parent.id
        assert thread.reply_count == 1
        assert len(thread.replies) == 1
        assert thread.replies[0].id == reply.id

    async def test_list_comment_threads_groups_orphan_siblings(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
    ) -> None:
        parent_id = uuid.uuid4()
        now = datetime.now(UTC)
        orphan_one = SimpleNamespace(
            id=uuid.uuid4(),
            case_id=test_case.id,
            workspace_id=case_comments_service.workspace_id,
            content="First orphan reply",
            parent_id=parent_id,
            user_id=case_comments_service.role.user_id,
            created_at=now,
            updated_at=now,
            last_edited_at=None,
            deleted_at=None,
        )
        orphan_two = SimpleNamespace(
            id=uuid.uuid4(),
            case_id=test_case.id,
            workspace_id=case_comments_service.workspace_id,
            content="Second orphan reply",
            parent_id=parent_id,
            user_id=case_comments_service.role.user_id,
            created_at=now,
            updated_at=now,
            last_edited_at=None,
            deleted_at=None,
        )

        with patch.object(
            case_comments_service,
            "_list_comment_rows",
            new=AsyncMock(return_value=[(orphan_one, None), (orphan_two, None)]),
        ):
            threads = await case_comments_service.list_comment_threads(test_case)

        assert len(threads) == 1
        assert threads[0].comment.id == orphan_one.id
        assert threads[0].reply_count == 1
        assert [reply.id for reply in threads[0].replies] == [orphan_two.id]

    @pytest.mark.parametrize(
        "operation", ["list_threads", "get_thread", "create_reply"]
    )
    async def test_threaded_comments_require_case_addons(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        audit_event_calls: list[SimpleNamespace],
        operation: str,
    ) -> None:
        parent = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Thread reply", parent_id=parent.id),
        )
        existing_audit_count = len(audit_event_calls)
        with patch.object(
            case_comments_service,
            "has_entitlement",
            new=AsyncMock(return_value=False),
        ):
            with pytest.raises(EntitlementRequired, match="case_addons"):
                match operation:
                    case "list_threads":
                        await case_comments_service.list_comment_threads(test_case)
                    case "get_thread":
                        await case_comments_service.get_comment_thread(reply.id)
                    case _:
                        await case_comments_service.create_comment(
                            test_case,
                            CaseCommentCreate(content="Reply", parent_id=parent.id),
                        )

        if operation == "create_reply":
            audit_events = audit_event_calls[existing_audit_count:]
            create_audits = [
                event for event in audit_events if event.action == "create"
            ]
            assert [event.status for event in create_audits[-2:]] == [
                AuditEventStatus.ATTEMPT.value,
                AuditEventStatus.FAILURE.value,
            ]
            assert create_audits[-1].data["parent_id"] == str(parent.id)

    async def test_create_reply_rejects_cross_case_parent(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        svc_role: Role,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Reply creation should reject parents from another case."""
        cases_service = CasesService(session=session, role=svc_role)
        existing_audit_count = len(audit_event_calls)
        first_case = await cases_service.create_case(
            case_params := CaseCreate(
                summary="First case",
                description="Case one",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            )
        )
        second_case = await cases_service.create_case(
            case_params.model_copy(update={"summary": "Second case"})
        )
        parent = await case_comments_service.create_comment(
            first_case,
            CaseCommentCreate(content="Parent", parent_id=None),
        )

        with pytest.raises(
            TracecatValidationError, match="Parent comment must belong to the same case"
        ):
            await case_comments_service.create_comment(
                second_case,
                CaseCommentCreate(content="Cross-case reply", parent_id=parent.id),
            )

        audit_events = audit_event_calls[existing_audit_count:]
        create_audits = [event for event in audit_events if event.action == "create"]
        assert [event.status for event in create_audits[-2:]] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.FAILURE.value,
        ]
        assert create_audits[-1].data["parent_id"] == str(parent.id)

    async def test_create_reply_rejects_reply_parent(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
    ) -> None:
        """Reply creation should reject replies to replies."""
        parent = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        with pytest.raises(
            TracecatValidationError, match="Replies cannot have replies"
        ):
            await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(content="Nested reply", parent_id=reply.id),
            )

    async def test_update_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Test updating a comment."""
        existing_audit_count = len(audit_event_calls)
        # Create a comment
        created_comment = await case_comments_service.create_comment(
            test_case, comment_create_params
        )

        # Update parameters
        update_params = CaseCommentUpdate(content="Updated test comment content")

        # Update comment
        updated_comment = await case_comments_service.update_comment(
            created_comment, update_params
        )
        assert updated_comment.content == update_params.content

        # Verify updates persisted
        retrieved_comment = await case_comments_service.get_comment(created_comment.id)
        assert retrieved_comment is not None
        assert retrieved_comment.content == update_params.content

        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_UPDATED
        assert case_events[-1].data["comment_id"] == str(created_comment.id)

        audit_events = audit_event_calls[existing_audit_count:]
        update_audits = [event for event in audit_events if event.action == "update"]
        assert [event.status for event in update_audits] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.SUCCESS.value,
        ]
        assert "content" not in update_audits[-1].data

    async def test_update_reply_emits_reply_activity(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        existing_audit_count = len(audit_event_calls)
        parent = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Parent", parent_id=None),
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        await case_comments_service.update_comment(
            reply,
            CaseCommentUpdate(content="Updated reply"),
        )

        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_REPLY_UPDATED

        audit_events = audit_event_calls[existing_audit_count:]
        update_audits = [event for event in audit_events if event.action == "update"]
        assert update_audits[-1].data["parent_id"] == str(parent.id)
        assert update_audits[-1].data["is_reply"] is True

    async def test_update_comment_rejects_workflow_backed_comments(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        workflow: Workflow,
    ) -> None:
        comment = CaseComment(
            id=uuid.uuid4(),
            workspace_id=case_comments_service.workspace_id,
            case_id=test_case.id,
            content="Run this workflow",
            user_id=case_comments_service.role.user_id,
            workflow_id=workflow.id,
            workflow_title=workflow.title,
            workflow_alias=workflow.alias,
            workflow_wf_exec_id="wf_123/exec_456",
            workflow_status=CaseCommentWorkflowStatus.RUNNING.value,
        )
        session.add(comment)
        await session.commit()
        await session.refresh(comment)

        with pytest.raises(
            TracecatValidationError,
            match="Workflow-backed comments cannot be edited",
        ):
            await case_comments_service.update_comment(
                comment,
                CaseCommentUpdate(content="Updated"),
            )

    async def test_update_comment_rejects_reparenting(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
    ) -> None:
        """Updating parent_id should be rejected."""
        parent = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Parent", parent_id=None),
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        with pytest.raises(
            TracecatValidationError, match="Changing a comment parent is not supported"
        ):
            await case_comments_service.update_comment(
                reply,
                CaseCommentUpdate(parent_id=parent.id),
            )

    async def test_update_comment_authorization(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        test_user_id: uuid.UUID,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Test that a user can only update their own comments."""
        existing_audit_count = len(audit_event_calls)
        # Create service with original user
        service1 = CaseCommentsService(session=session, role=svc_role)

        # Create a comment as the first user
        created_comment = await service1.create_comment(
            test_case, comment_create_params
        )

        # Create a different role with a different user ID
        different_role = Role(
            type=svc_role.type,
            user_id=test_user_id,  # Different user ID
            workspace_id=svc_role.workspace_id,
            organization_id=svc_role.organization_id,
            service_id=svc_role.service_id,
            scopes=ADMIN_SCOPES,
        )

        # Create service with different user
        service2 = CaseCommentsService(session=session, role=different_role)

        # Try to update the comment with a different user
        update_params = CaseCommentUpdate(content="Attempted update by different user")

        # Should raise authorization error
        with pytest.raises(TracecatAuthorizationError):
            await service2.update_comment(created_comment, update_params)

        # Verify the comment wasn't updated
        retrieved_comment = await service1.get_comment(created_comment.id)
        assert retrieved_comment is not None
        assert retrieved_comment.content == comment_create_params.content

        audit_events = audit_event_calls[existing_audit_count:]
        failed_update_audits = [
            event for event in audit_events if event.action == "update"
        ]
        assert [event.status for event in failed_update_audits] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.FAILURE.value,
        ]

    async def test_update_comment_rejects_null_user_for_service_account(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
    ) -> None:
        comment = CaseComment(
            id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            case_id=test_case.id,
            content="System comment",
            user_id=None,
        )
        session.add(comment)
        await session.commit()
        await session.refresh(comment)

        service_account_role = svc_role.model_copy(
            update={
                "type": "service_account",
                "user_id": None,
                "service_account_id": uuid.uuid4(),
                "bound_workspace_id": svc_role.workspace_id,
                "scopes": ADMIN_SCOPES,
            }
        )
        service = CaseCommentsService(session=session, role=service_account_role)

        with pytest.raises(
            TracecatAuthorizationError, match="You cannot update this comment"
        ):
            await service.update_comment(
                comment,
                CaseCommentUpdate(content="Updated by service account"),
            )

    async def test_admin_can_delete_other_users_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        test_user_id: uuid.UUID,
    ) -> None:
        created_comment = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        author_id = created_comment.user_id
        admin_role = svc_role.model_copy(
            update={"user_id": test_user_id, "scopes": ADMIN_SCOPES}
        )

        await CaseCommentsService(session=session, role=admin_role).delete_comment(
            created_comment
        )

        deleted = await case_comments_service.get_comment(created_comment.id)
        assert deleted is not None
        assert deleted.deleted_at is not None
        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_DELETED
        assert case_events[-1].user_id == test_user_id
        assert case_events[-1].data["author_id"] == str(author_id)
        assert case_events[-1].data["delete_mode"] == "soft"

    async def test_admin_can_soft_delete_other_users_thread_root(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        test_user_id: uuid.UUID,
    ) -> None:
        parent = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Parent", parent_id=None)
        )
        await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Reply", parent_id=parent.id)
        )
        admin_role = svc_role.model_copy(
            update={"user_id": test_user_id, "scopes": ADMIN_SCOPES}
        )

        await CaseCommentsService(session=session, role=admin_role).delete_comment(
            parent
        )

        soft_deleted = await case_comments_service.get_comment(parent.id)
        assert soft_deleted is not None
        assert soft_deleted.deleted_at is not None
        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_DELETED
        assert case_events[-1].data["delete_mode"] == "soft"
        assert case_events[-1].data["author_id"] == str(parent.user_id)

    async def test_editor_cannot_delete_comments(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        test_user_id: uuid.UUID,
    ) -> None:
        created_comment = await case_comments_service.create_comment(
            test_case, comment_create_params
        )
        editor_role = svc_role.model_copy(
            update={"user_id": test_user_id, "scopes": EDITOR_SCOPES}
        )

        with pytest.raises(ScopeDeniedError):
            await CaseCommentsService(session=session, role=editor_role).delete_comment(
                created_comment
            )

        assert await case_comments_service.get_comment(created_comment.id) is not None

    async def test_service_account_can_delete_system_comment(
        self,
        session: AsyncSession,
        svc_role: Role,
        test_case: Case,
    ) -> None:
        comment = CaseComment(
            id=uuid.uuid4(),
            workspace_id=svc_role.workspace_id,
            case_id=test_case.id,
            content="System comment",
            user_id=None,
        )
        session.add(comment)
        await session.commit()
        await session.refresh(comment)
        service_account_role = svc_role.model_copy(
            update={
                "type": "service_account",
                "user_id": None,
                "service_account_id": uuid.uuid4(),
                "bound_workspace_id": svc_role.workspace_id,
                "scopes": ADMIN_SCOPES,
            }
        )
        service = CaseCommentsService(session=session, role=service_account_role)

        await service.delete_comment(comment)

        deleted = await service.get_comment(comment.id)
        assert deleted is not None
        assert deleted.deleted_at is not None
        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_DELETED
        assert case_events[-1].data["author_id"] is None

    async def test_delete_comment(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        comment_create_params: CaseCommentCreate,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Test deleting a comment."""
        existing_audit_count = len(audit_event_calls)
        # Create a comment
        created_comment = await case_comments_service.create_comment(
            test_case, comment_create_params
        )

        # Delete the comment
        await case_comments_service.delete_comment(created_comment)

        # The row is kept but hidden from listings
        deleted_comment = await case_comments_service.get_comment(created_comment.id)
        assert deleted_comment is not None
        assert deleted_comment.deleted_at is not None
        assert deleted_comment.content == created_comment.content
        assert await case_comments_service.list_comments(test_case) == []
        assert await case_comments_service.list_comment_threads(test_case) == []

        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_DELETED
        assert case_events[-1].data["delete_mode"] == "soft"

        audit_events = audit_event_calls[existing_audit_count:]
        delete_audits = [event for event in audit_events if event.action == "delete"]
        assert [event.status for event in delete_audits] == [
            AuditEventStatus.ATTEMPT.value,
            AuditEventStatus.SUCCESS.value,
        ]
        assert "content" not in delete_audits[-1].data
        assert delete_audits[-1].data["delete_mode"] == "soft"

    async def test_delete_reply_soft_deletes_and_hides_it(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
    ) -> None:
        """Deleted replies are kept in the database but hidden from the thread."""
        parent = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Parent", parent_id=None),
        )
        reply = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        await case_comments_service.delete_comment(reply)

        deleted_reply = await case_comments_service.get_comment(reply.id)
        assert deleted_reply is not None
        assert deleted_reply.deleted_at is not None

        threads = await case_comments_service.list_comment_threads(test_case)
        assert len(threads) == 1
        assert threads[0].comment.id == parent.id
        assert threads[0].replies == []
        assert threads[0].reply_count == 0
        thread = await case_comments_service.get_comment_thread(parent.id)
        assert thread is not None
        assert thread.replies == []
        assert [c.id for c in await case_comments_service.list_comments(test_case)] == [
            parent.id
        ]

        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_REPLY_DELETED
        assert case_events[-1].data["delete_mode"] == "soft"

    async def test_deleted_thread_starter_hidden_once_replies_are_deleted(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
    ) -> None:
        parent = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Parent", parent_id=None)
        )
        reply = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Reply", parent_id=parent.id)
        )

        await case_comments_service.delete_comment(parent)
        threads = await case_comments_service.list_comment_threads(test_case)
        assert [t.comment.id for t in threads] == [parent.id]
        assert threads[0].comment.is_deleted is True

        await case_comments_service.delete_comment(reply)
        assert await case_comments_service.list_comment_threads(test_case) == []
        assert await case_comments_service.list_comments(test_case) == []
        assert await case_comments_service.get_comment_thread(parent.id) is None

    async def test_delete_thread_starter_with_replies_soft_deletes(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        """Top-level comments with replies are soft deleted and rendered as tombstones."""
        existing_audit_count = len(audit_event_calls)
        preset = await _create_agent_preset(
            session,
            case_comments_service.workspace_id,
            name="Tombstoned comment agent",
        )
        parent = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(
                content=_mention_token("Tombstoned comment agent", preset.id),
                parent_id=None,
            ),
        )
        await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        await case_comments_service.delete_comment(parent)

        deleted_parent = await case_comments_service.get_comment(parent.id)
        assert deleted_parent is not None
        assert deleted_parent.deleted_at is not None

        threads = await case_comments_service.list_comment_threads(test_case)
        assert len(threads) == 1
        assert threads[0].comment.id == parent.id
        assert threads[0].comment.is_deleted is True
        assert threads[0].comment.content == "Comment deleted"
        assert threads[0].comment.mentions[0].target_id == preset.id

        case_events = await _load_case_events(session, test_case.id)
        assert case_events[-1].type == CaseEventType.COMMENT_DELETED
        assert case_events[-1].data["delete_mode"] == "soft"

        audit_events = audit_event_calls[existing_audit_count:]
        delete_audits = [event for event in audit_events if event.action == "delete"]
        assert delete_audits[-1].data["delete_mode"] == "soft"
        assert "content" not in delete_audits[-1].data

    async def test_delete_comment_is_idempotent(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        comment = await case_comments_service.create_comment(
            test_case, CaseCommentCreate(content="Leaf", parent_id=None)
        )

        await case_comments_service.delete_comment(comment)
        event_count = len(await _load_case_events(session, test_case.id))
        audit_count = len(audit_event_calls)

        deleted = await case_comments_service.get_comment(comment.id)
        assert deleted is not None
        await case_comments_service.delete_comment(deleted)

        assert len(await _load_case_events(session, test_case.id)) == event_count
        assert len(audit_event_calls) == audit_count

    async def test_delete_thread_starter_with_replies_is_idempotent(
        self,
        case_comments_service: CaseCommentsService,
        session: AsyncSession,
        test_case: Case,
        audit_event_calls: list[SimpleNamespace],
    ) -> None:
        parent = await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Parent", parent_id=None),
        )
        await case_comments_service.create_comment(
            test_case,
            CaseCommentCreate(content="Reply", parent_id=parent.id),
        )

        await case_comments_service.delete_comment(parent)
        event_count = len(await _load_case_events(session, test_case.id))
        audit_count = len(audit_event_calls)

        deleted_parent = await case_comments_service.get_comment(parent.id)
        assert deleted_parent is not None
        await case_comments_service.delete_comment(deleted_parent)

        assert len(await _load_case_events(session, test_case.id)) == event_count
        assert len(audit_event_calls) == audit_count

    async def test_create_comment_swallows_success_audit_failures(
        self,
        case_comments_service: CaseCommentsService,
        test_case: Case,
    ) -> None:
        async def audit_side_effect(
            *,
            action: str,
            comment_id: uuid.UUID,
            status: AuditEventStatus,
            data: dict[str, object],
        ) -> None:
            del action, comment_id, data
            if status is AuditEventStatus.SUCCESS:
                raise RuntimeError("audit store unavailable")

        with patch.object(
            case_comments_service,
            "_audit_comment_event",
            new=AsyncMock(side_effect=audit_side_effect),
        ):
            created_comment = await case_comments_service.create_comment(
                test_case,
                CaseCommentCreate(content="Comment", parent_id=None),
            )

        assert created_comment.id is not None
        assert await case_comments_service.get_comment(created_comment.id) is not None
