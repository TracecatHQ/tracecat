"""Service for managing agent sessions."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

import orjson
from claude_agent_sdk.types import Message as ClaudeSDKMessage
from claude_agent_sdk.types import TextBlock, UserMessage
from pydantic import ValidationError
from sqlalchemy import (
    Select,
    and_,
    case,
    column,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import defer
from tracecat_ee.workspace_chat.policy import is_workspace_chat_entitled

import tracecat.artifacts.projection as artifact_projection
from tracecat.agent.adapter.vercel import is_text_ui_part
from tracecat.agent.approvals.decisions import submitted_decision
from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.approvals.policy import ApproverNotAllowedError
from tracecat.agent.approvals.submission import (
    ApprovalDecisionInvalidError,
    ApprovalNoLongerActiveError,
    ApprovalSubmissionService,
)
from tracecat.agent.approvals.types import (
    ApprovalAlreadyApplied,
    ApprovalDelivered,
    SubmittedDecision,
)
from tracecat.agent.backends.access import (
    missing_backend_entitlement,
    require_backend_entitlement,
    session_backend_not_entitled,
)
from tracecat.agent.backends.base import AgentBackend, workflow_context
from tracecat.agent.backends.registry import (
    find_agent_backend,
    get_agent_backend,
)
from tracecat.agent.backends.selection import select_backend_id
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    SessionCleanup,
    SessionDeleteContext,
    SessionDispatchUncertain,
    SessionForkContext,
    SessionHistoryAdapter,
    SessionTurnActiveError,
    SessionTurnContext,
    SessionWorkflowContext,
    SteerAlreadyDeliveredError,
    TurnAlreadyStarted,
)
from tracecat.agent.channels.messages import ChannelMessage
from tracecat.agent.channels.types import ChannelIdentity
from tracecat.agent.channels.users.service import linked_members
from tracecat.agent.common.types import MCPServerConfig
from tracecat.agent.control.enums import CommandState
from tracecat.agent.control.schemas import (
    AgentCancelControl,
    AgentControlReceipt,
    AgentControlRequest,
    AgentControlStatus,
    AgentSteerControl,
    AgentWithdrawControl,
)
from tracecat.agent.control.store import find_delivered_steer
from tracecat.agent.mcp.metadata import sanitize_message_tool_inputs
from tracecat.agent.peers.roster import AgentPeerRosterService
from tracecat.agent.peers.types import (
    PeerAccessError,
    PeerBusyError,
    PeerDelivery,
    PeerDeliveryResult,
    PeerInfo,
    PeerTicket,
)
from tracecat.agent.preset.prompts import AgentPresetBuilderPrompt
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.references.prompts import artifact_mention_prompt
from tracecat.agent.runtime.claude_code.session_lines import (
    APPROVAL_INTERRUPT_CONTENT_EXACT,
    APPROVAL_INTERRUPT_CONTENT_MARKERS,
    DISPLAY_ONLY_SESSION_LINE_FLAG,
    is_approval_interrupt_tool_result,
    is_display_only_session_line,
    is_meta_session_line,
    is_model_context_session_line,
    mark_hidden_continuation,
    session_line_uuid,
)
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.auto_title import (
    AUTO_TITLE_EXPECTED_ERRORS,
    AutoTitlePlan,
    build_auto_title_service_role,
    persist_auto_title,
    resolve_auto_title_plan,
    resolve_final_auto_title,
)
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.history import (
    SessionHistoryContent,
    decode_raw_session_line,
    prepare_session_history,
)
from tracecat.agent.session.prompt_origin import resolve_prompt_origin
from tracecat.agent.session.results import (
    DecisionRecorded,
    DecisionRejected,
    DecisionResult,
    MessageResult,
    RunAlreadyFinished,
    RunBusy,
    RunRef,
    RunStarted,
    RunSteered,
    RunStopping,
    RunSuperseded,
    StopResult,
)
from tracecat.agent.session.schemas import (
    AgentPendingMessageRead,
    AgentSessionCancelResponse,
    AgentSessionCreate,
    AgentSessionPendingRead,
    AgentSessionRead,
    AgentSessionUpdate,
)
from tracecat.agent.session.title_generator import (
    TITLE_PROMPT_MAX_CHARS,
    generate_session_title,
    generate_session_title_with_target,
    is_broken_session_title,
)
from tracecat.agent.session.types import (
    AgentSessionEntity,
    PreparedAgentTurn,
    SessionAccess,
    TurnLifecycle,
    TurnLifecycleResult,
    is_session_owner,
)
from tracecat.agent.session.views import build_session_read
from tracecat.agent.skill.builtin import BUILTIN_WORKSPACE_CHAT_SKILLS
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.feed import (
    SessionFeedEventType,
    SessionFeedSnapshot,
    publish_session_event,
)
from tracecat.agent.subagents import (
    ResolvedAgentsConfig,
)
from tracecat.agent.types import (
    AgentConfig,
    ClaudeSDKMessageTA,
)
from tracecat.artifacts.bindings import ArtifactSideEffect
from tracecat.artifacts.schemas import Artifact, ArtifactAdapter, ArtifactType
from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.authz.service import query_effective_scopes
from tracecat.cases.prompts import CaseCopilotPrompts
from tracecat.chat.constants import CHANNEL_MESSAGE_DATA_PART_TYPE
from tracecat.chat.enums import MessageKind
from tracecat.chat.schemas import (
    ApprovalDecision,
    ApprovalRead,
    BasicChatRequest,
    ChatMessage,
    ChatPageContext,
    ChatReadMinimal,
    ChatRequest,
    ChatResponse,
    ContinueRunRequest,
    MessageAuthor,
    PeerMessagePayload,
    PeerNoticePayload,
    VercelChatRequest,
)
from tracecat.chat.service import ChatService
from tracecat.chat.tools import (
    WORKSPACE_CHAT_FORMS_TOOLS,
    filter_workspace_chat_tools_for_scopes,
    get_default_tools,
)
from tracecat.concurrency import rejoin_future_on_cancel
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    AgentSession,
    AgentSessionHistory,
    AgentSessionThread,
    Approval,
    Case,
    Chat,
    Organization,
    User,
    Workflow,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatServiceError,
    TracecatValidationError,
)
from tracecat.identifiers import UserID
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.workspaces.prompts import WorkspaceCopilotPrompts, form_page_context

if TYPE_CHECKING:
    from tracecat.agent.executor.schemas import ToolExecutionResult

# Past the submit timeout plus a queued turn, a marker-only continuation is lost.
_UNANSWERED_CONTINUATION_SECONDS = 30
AGENT_SESSION_EXECUTION_SCOPES: frozenset[str] = frozenset(
    {
        "action:*:execute",
        "agent:read",
        "org:secret:read",
        "secret:read",
        "workflow:execute",
    }
)
_background_tasks: set[asyncio.Task[None]] = set()
# Caps both the attempts a message's run lookup walks and a start's retries.
_MESSAGE_ADMISSION_TRIES = 5
# Base wait before retrying a peer message whose recipient's turn is settling.
_PEER_SETTLE_BACKOFF_SECONDS = 0.5
# Base wait before retrying start_message after a closing turn rejects a steer.
_STEER_SETTLE_BACKOFF_SECONDS = 0.25

# How a peer message joins a busy session; see ``_peer_join``.
type _PeerJoin = Literal["steer", "queue", "wait"]
# Session kinds a service may start with no owning user. Without an owner,
# anyone in the workspace who may run agents may act on them.
_SHARED_WHEN_OWNERLESS = frozenset(
    {AgentSessionEntity.EXTERNAL_CHANNEL, AgentSessionEntity.AGENT_PRESET}
)


class SubagentSessionReadOnlyError(ValueError):
    """A direct turn or steer targeted a spawned subagent session."""


class ImportedSessionReadOnlyError(SubagentSessionReadOnlyError):
    """A turn, steer, or fork targeted a session that a case import created."""


def _require_parent_session(agent_session: AgentSession) -> None:
    # An imported session is a record of a chat that ran on another instance:
    # its harness state was never here, so it cannot be continued.
    if agent_session.imported_at is not None:
        raise ImportedSessionReadOnlyError(
            "Imported chat sessions are read-only and cannot receive new messages"
        )
    # Only the parent's runtime executes a spawned child; a direct turn would
    # target a harness binding it does not own.
    if agent_session.spawned_by_session_id is not None:
        raise SubagentSessionReadOnlyError(
            "Subagent sessions are read-only; message the parent session instead"
        )


def message_run_id(session_id: uuid.UUID, request_id: str, attempt: int) -> uuid.UUID:
    """The run a message input starts: stable across retries of ``request_id``.

    Attempt 0 is the input's own run; a later attempt replaces a tombstoned one.
    """
    run_id = uuid.uuid5(session_id, request_id)
    return run_id if attempt == 0 else uuid.uuid5(run_id, f"attempt:{attempt}")


async def complete_auto_title(plan: AutoTitlePlan) -> str | None:
    """Run the outbound auto-title LLM call with no DB session held, then persist.

    Opens short-lived DB sessions only to record passthrough usage and to
    persist a new title via compare-and-set update.

    Returns:
        The persisted new title when the compare-and-set update succeeded, or
        ``None`` when generation failed, was skipped, or lost a concurrent rename.
    """
    log = logger.bind(
        session_id=str(plan.session_id),
        entity_type=plan.entity_type,
        prompt_length=len(plan.prompt),
        old_title_length=len(plan.expected_title),
    )
    try:
        generated_title = await generate_session_title_with_target(
            user_prompt=plan.prompt,
            target=plan.target,
            role=plan.service_role,
            agent_session_id=plan.session_id,
        )
    except AUTO_TITLE_EXPECTED_ERRORS as e:
        log.warning(
            "session_auto_title_failure",
            error=str(e),
            error_type=type(e).__name__,
        )
        return None

    resolved = resolve_final_auto_title(
        session_id=plan.session_id,
        entity_type=plan.entity_type,
        prompt=plan.prompt,
        expected_title=plan.expected_title,
        generated_title=generated_title,
    )
    if resolved is None:
        return None

    new_title, used_fallback = resolved
    try:
        async with AgentSessionService.with_session(role=plan.role) as service:
            return await service.persist_auto_title(
                session_id=plan.session_id,
                entity_type=plan.entity_type,
                prompt_length=len(plan.prompt),
                expected_title=plan.expected_title,
                new_title=new_title,
                used_fallback=used_fallback,
            )
    except (SQLAlchemyError, TimeoutError) as e:
        log.warning(
            "session_auto_title_failure",
            new_title_length=len(new_title),
            error=str(e),
            error_type=type(e).__name__,
        )
        return None


async def _auto_title_session(
    *,
    session_id: uuid.UUID,
    user_prompt: str,
    expected_title: str,
    role: Role,
) -> None:
    """Best-effort auto-title using short-lived database sessions.

    Resolves model/credentials and releases the initial database session before
    awaiting the outbound LLM request, then opens a short session only to
    persist the generated title. Expected generation errors are handled
    internally; anything else propagates to the task's done callback so
    programming/database faults surface in logs.
    """
    async with AgentSessionService.with_session(role=role) as service:
        agent_session = await service.get_session(session_id)
        if agent_session is None:
            logger.info(
                "session_auto_title_skip",
                session_id=str(session_id),
                prompt_length=len(user_prompt.strip()),
                reason="session_not_found",
            )
            return
        plan = await service.prepare_auto_title(
            agent_session,
            user_prompt,
            expected_title=expected_title,
        )

    if plan is not None:
        await complete_auto_title(plan)


def _finalize_auto_title_task(
    task: asyncio.Task[None], *, session_id: uuid.UUID
) -> None:
    _background_tasks.discard(task)
    if task.cancelled():
        return
    if (exc := task.exception()) is not None:
        logger.error(
            "session_auto_title_failure",
            session_id=str(session_id),
            error=str(exc),
            error_type=type(exc).__name__,
        )


def _retried_channel_message(ui_message: Any) -> ChannelMessage | None:
    """The channel message a Retry resends, when the UI message carries one."""
    for part in ui_message.parts:
        if part.get("type") == CHANNEL_MESSAGE_DATA_PART_TYPE:
            try:
                return ChannelMessage.model_validate(part.get("data"))
            except ValidationError as e:
                raise TracecatValidationError("Invalid channel message") from e
    return None


def refuse_channel_envelope(prompt: str) -> None:
    """Refuse a prompt that reads as a channel message.

    Channel ingress writes envelopes through ``send_message``, never these paths.
    """
    if ChannelMessage.parse(prompt.lstrip()) is not None:
        raise TracecatValidationError(
            "A message from Tracecat can't be a channel message"
        )


def refuse_peer_text(text: str) -> None:
    """Refuse peer text the agent runtime would read as a command or a channel message.

    A root prompt whose first word is ``/compact`` compacts the session instead
    of reaching the model, and the runtime's queue accepts it; a peer must not.
    """
    if text.split(maxsplit=1)[:1] == ["/compact"]:
        raise TracecatValidationError("A peer message can't be a /compact command")
    refuse_channel_envelope(text)


def _extract_vercel_user_prompt(ui_message: Any) -> str | None:
    # A retried channel message resends its envelope, not just its text.
    if (retried := _retried_channel_message(ui_message)) is not None:
        return retried.render()
    text_parts = [part["text"] for part in ui_message.parts if is_text_ui_part(part)]
    return "\n".join(text_parts) or None


@dataclass
class SessionHistoryData:
    """Data structure for session history loaded from DB."""

    sdk_session_id: str
    sdk_session_data: str
    is_fork: bool = False  # If True, SDK should use fork_session=True


def _session_history_content(
    entry: AgentSessionHistory,
) -> SessionHistoryContent | None:
    """Load exact raw content when available, else return the JSONB projection.

    Callers must treat the returned ``content`` dict as read-only and
    copy-on-write before mutating any keys.
    """
    raw_session_line = entry.raw_session_line
    if isinstance(raw_session_line, (bytes, bytearray, memoryview)):
        try:
            return decode_raw_session_line(raw_session_line)
        except (UnicodeDecodeError, ValueError) as exc:
            logger.warning(
                "Ignoring invalid raw agent session line",
                session_history_id=entry.id,
                error=str(exc),
            )
    elif raw_session_line is not None:
        logger.warning(
            "Ignoring raw agent session line with invalid type",
            session_history_id=entry.id,
            raw_type=type(raw_session_line).__name__,
        )

    content = entry.content
    if not isinstance(content, dict):
        return None
    return SessionHistoryContent(
        content=content,
        raw_line=None,
    )


@dataclass(frozen=True)
class StreamResumeState:
    """Transport-neutral state for deciding whether a session stream is live."""

    lifecycle: TurnLifecycle
    curr_run_id: uuid.UUID | None
    active_stream_id: uuid.UUID | None
    has_live_stream: bool


class SessionAwaitingApprovalsError(ValueError):
    """A new message arrived while the session waits for approval decisions."""


@dataclass(frozen=True, slots=True)
class MessageAdmission:
    """Whether a session takes a new message: what the checks found."""

    awaiting_approvals: bool
    missing_entitlement: Entitlement | None
    entity_type: AgentSessionEntity

    def raise_if_refused(self) -> None:
        """Raises:
        SessionAwaitingApprovalsError: If the session waits for approvals.
        EntitlementRequired: If the session's backend is no longer entitled.
        """
        if self.awaiting_approvals:
            raise SessionAwaitingApprovalsError(
                "This session is waiting for approval decisions. "
                "Submit all pending approvals before sending another message."
            )
        if self.missing_entitlement is not None:
            raise session_backend_not_entitled(
                self.missing_entitlement, entity_type=self.entity_type
            )


def _peer_message_text(from_session_id: uuid.UUID, text: str) -> str:
    """A peer agent's message as its recipient reads it: who sent it, then the text.

    It names the sender by ID only: its title is shown only to those who may act
    on it, and the recipient's readers may not.
    """
    return (
        f"Message from peer agent session {from_session_id}. Reply by sending a"
        f" peer message to session {from_session_id} if a reply is needed.\n\n{text}"
    )


def _display_text(text: str, *, origin: UserMessageOrigin | None) -> str:
    """A user message's text as people read it: a channel message's summary."""
    if origin == UserMessageOrigin.CHANNEL and (message := ChannelMessage.parse(text)):
        return message.summary_text()
    return text


def _channel_message_of(message: ClaudeSDKMessage) -> ChannelMessage | None:
    """The channel message a user message's lone text renders, if any."""
    if not isinstance(message, UserMessage):
        return None
    content = message.content
    if isinstance(content, str):
        return ChannelMessage.parse(content)
    if len(content) == 1 and isinstance(text := content[0], TextBlock):
        return ChannelMessage.parse(text.text)
    return None


def _valid_uuid_str(value: object) -> str | None:
    """Return ``value`` if it parses as a UUID string, else ``None``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        uuid.UUID(value)
    except ValueError:
        return None
    return value


def _session_line_time(content: Mapping[str, Any]) -> datetime | None:
    """When the runtime wrote a session line; rows are inserted in batches later."""
    match content.get("timestamp"):
        case str(raw):
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                return None
        case _:
            return None


def _history_entry_time(
    content: Mapping[str, Any],
    entry: Any,
    created_at_by_surrogate: Mapping[int, datetime] | None = None,
) -> datetime | None:
    """Return the runtime line timestamp, falling back to the DB row timestamp."""
    if (line_time := _session_line_time(content)) is not None:
        return line_time
    created = getattr(entry, "created_at", None)
    if isinstance(created, datetime):
        return created
    if created_at_by_surrogate:
        surrogate_id = getattr(entry, "surrogate_id", None)
        if isinstance(surrogate_id, int) and not isinstance(surrogate_id, bool):
            return created_at_by_surrogate.get(surrogate_id)
    return None


# How long a backend's post-delete cleanup may run; it should only start work.
SESSION_CLEANUP_TIMEOUT_SECONDS = 10


async def _run_session_cleanup(cleanup: SessionCleanup, session_id: uuid.UUID) -> None:
    """Run a committed delete's cleanup, bounded, logging rather than raising."""
    try:
        async with asyncio.timeout(SESSION_CLEANUP_TIMEOUT_SECONDS):
            await cleanup()
    # The caller's cancellation never reaches this (see `delete_session`), so
    # a cancellation here is the cleanup's own.
    except (asyncio.CancelledError, Exception) as e:
        # The error's text may carry backend or provider detail; log its type.
        logger.warning(
            "Agent session cleanup failed",
            session_id=session_id,
            error_type=type(e).__name__,
        )


class AgentSessionService(BaseWorkspaceService):
    """Service for managing agent sessions and history."""

    service_name = "agent-session"

    def __init__(self, session: Any, role: Role | None = None) -> None:
        super().__init__(session, role=role)
        # Request-scoped memoization for pre-dispatch reads on this DB session.
        self._forms_enabled_cache: bool | None = None
        self._workspace_chat_entitled_cache: bool | None = None
        self._first_prompt_cache: dict[uuid.UUID, bool] = {}

    def mark_workspace_chat_entitled(self) -> None:
        """Record that this request already verified the Workspace Chat entitlement."""
        self._workspace_chat_entitled_cache = True

    @property
    def execution_role(self) -> Role:
        """Return the actor role with trusted agent execution scopes.

        Agent admission and user-facing tool filtering must continue to use
        ``self.role``. The derived role is only for trusted orchestration that
        resolves agent resources and dispatches tools already present in the
        compiled allowlist. The sandbox receives scoped tokens, not this role.
        """
        scopes = (self.role.scopes or frozenset()) | AGENT_SESSION_EXECUTION_SCOPES
        return self.role.model_copy(update={"scopes": scopes})

    async def _get_default_tools(self, entity_type: AgentSessionEntity) -> list[str]:
        """Get default tools for a session entity type."""
        return get_default_tools(entity_type.value)

    async def _resolve_builtin_workspace_chat_skills(self) -> list[str] | None:
        """Always-on platform skills staged for entitled workspace-chat sessions.

        Returns server-owned image asset keys, or ``None`` when the org is not
        entitled. The executor resolves each through the platform catalog and
        stages it in the namespaced plugin, separately from workspace skills.
        """
        if isinstance(self, AgentSessionService):
            if self._workspace_chat_entitled_cache is None:
                self._workspace_chat_entitled_cache = await is_workspace_chat_entitled(
                    self.session, self.role
                )
            entitled = self._workspace_chat_entitled_cache
        else:
            entitled = await is_workspace_chat_entitled(self.session, self.role)
        if not entitled:
            return None
        return list(BUILTIN_WORKSPACE_CHAT_SKILLS)

    async def _forms_enabled(self) -> bool:
        """Whether this organization has the forms entitlement."""
        if self._forms_enabled_cache is None:
            self._forms_enabled_cache = await is_org_entitled(
                self.session, self.organization_id, Entitlement.FORMS
            )
        return self._forms_enabled_cache

    async def _page_context_prompt(
        self, agent_session: AgentSession, page_context: ChatPageContext | None
    ) -> str | None:
        """Build the context line for the page a Workspace chat is docked on.

        The line only echoes the ID the caller sent; the form tools still check
        access. Only ``form`` pages exist, so forms must be enabled.
        """
        if (
            page_context is None
            or agent_session.entity_type != AgentSessionEntity.WORKSPACE_CHAT
            or not await self._forms_enabled()
        ):
            return None
        return form_page_context(page_context.id)

    async def _resolve_workspace_chat_actions(
        self,
        agent_session: AgentSession,
    ) -> list[str] | None:
        """Merge always-on Workspace chat defaults with the session's extras.

        Defaults are derived at runtime (never frozen per session), so they stay
        current and are always present. ``agent_session.tools`` holds only the
        extra tools the user added in the chat tools dialog.
        """
        defaults = await self._get_default_tools(AgentSessionEntity.WORKSPACE_CHAT)
        extras = agent_session.tools or []
        if await self._forms_enabled():
            defaults = [*defaults, *WORKSPACE_CHAT_FORMS_TOOLS]
        else:
            # Extras saved while forms were enabled would fail every turn.
            extras = [tool for tool in extras if not tool.startswith("core.forms.")]
        merged = list(dict.fromkeys([*defaults, *extras]))
        # Chat tools execute under the executor service principal, which the
        # internal API routes authorize against the service allowlist rather than
        # the chat user's RBAC. Enforce the caller's action scopes here -- the
        # last point where the user's real role is available -- so `agent:execute`
        # alone cannot grant workflow create/edit or case delete via these tools.
        return filter_workspace_chat_tools_for_scopes(merged, role=self.role)

    async def _resolve_session_mcp_servers(
        self,
        agent_session: AgentSession,
        agent_svc: AgentManagementService,
    ) -> list[MCPServerConfig] | None:
        """Resolve attached MCP integration IDs into boundary-safe server refs."""
        if not agent_session.mcp_integrations or agent_svc.presets is None:
            return None
        return await agent_svc.presets.resolve_mcp_integration_refs(
            agent_session.mcp_integrations
        )

    async def _validate_session_mcp_integrations(
        self, mcp_integrations: list[str] | None
    ) -> None:
        """Validate session-attached MCP integrations before persistence."""
        if not mcp_integrations:
            return
        preset_service = AgentPresetService(self.session, self.role)
        await preset_service.load_selected_mcp_integrations(mcp_integrations)

    async def create_session(
        self,
        args: AgentSessionCreate,
        *,
        channel_context: dict[str, Any] | None = None,
        agents_binding: ResolvedAgentsConfig | None = None,
        persist_agents_binding: bool = True,
        trigger_chain: Sequence[uuid.UUID] = (),
        source_wf_exec_id: str | None = None,
        curr_run_id: uuid.UUID | None = None,
        turn_claim_run_id: str | None = None,
    ) -> AgentSession:
        """Create a new agent session.

        Args:
            args: Session creation parameters.
            channel_context: Trusted external channel metadata to bind to session.
            trigger_chain: The triggers that led to the session
                (``tracecat.triggers.chain``). Internal; never taken from a
                request body.
            source_wf_exec_id: Execution ID of the workflow run creating the
                session. Internal; never taken from a request body.
            agents_binding: Already-resolved internal subagent binding from the
                workflow.
            persist_agents_binding: Store legacy session topology. New durable
                turns keep their resolved topology in Temporal history instead.

        Returns:
            The created AgentSession model.

        Raises:
            EntitlementRequired: If the backend needs an entitlement the
                organization lacks.
        """
        # Callers that do not pin a backend get the one selected for the surface.
        if "backend_id" not in args.model_fields_set:
            backend_id = await select_backend_id(
                self.session, self.organization_id, args.entity_type
            )
            args = args.model_copy(update={"backend_id": backend_id})
        await require_backend_entitlement(
            self.session,
            self.organization_id,
            args.backend_id,
            entity_type=args.entity_type,
        )
        backend = get_agent_backend(args.backend_id, harness_type=args.harness_type)
        if args.spawned_by_session_id is not None:
            if await self.get_session(args.spawned_by_session_id) is None:
                raise TracecatNotFoundError(
                    "Parent session not found in this workspace"
                )
        # Apply default tools based on entity type if tools not provided.
        # Workspace chat merges its always-on defaults at runtime instead, so
        # ``tools`` stores only the extras the user added (never the defaults).
        tools = args.tools
        if (
            not tools
            and args.entity_type
            and args.entity_type is not AgentSessionEntity.WORKSPACE_CHAT
        ):
            tools = await self._get_default_tools(args.entity_type)
        logical_preset_id = self._resolve_logical_preset_id(
            entity_type=args.entity_type,
            entity_id=args.entity_id,
            agent_preset_id=args.agent_preset_id,
        )
        pinned_preset_version_id = await self._validate_preset_version_for_assignment(
            entity_type=args.entity_type,
            entity_id=args.entity_id,
            agent_preset_id=args.agent_preset_id,
            agent_preset_version_id=args.agent_preset_version_id,
        )
        if not persist_agents_binding:
            resolved_agents_binding = None
        elif agents_binding is not None:
            resolved_agents_binding = agents_binding.model_dump(mode="json")
        else:
            resolved_agents_binding = (
                await self._resolve_agents_binding_for_preset_version_id(
                    pinned_preset_version_id
                )
            )
        await self._validate_session_mcp_integrations(args.mcp_integrations)

        agent_session = AgentSession(
            workspace_id=self.workspace_id,
            # Metadata
            title=args.title,
            created_by=self.role.user_id,
            entity_type=args.entity_type.value,
            entity_id=args.entity_id,
            channel_context=channel_context,
            tools=tools,
            mcp_integrations=args.mcp_integrations,
            agent_preset_id=logical_preset_id,
            agent_preset_version_id=pinned_preset_version_id,
            agents_binding=resolved_agents_binding,
            # Harness
            backend_id=args.backend_id,
            harness_type=args.harness_type or backend.default_harness,
            curr_run_id=curr_run_id,
            turn_claim_run_id=turn_claim_run_id,
            spawned_by_session_id=args.spawned_by_session_id,
            trigger_chain=list(trigger_chain),
            source_wf_exec_id=source_wf_exec_id,
        )
        # Use provided ID if given, otherwise DB default generates one
        if args.id:
            agent_session.id = args.id
        self.session.add(agent_session)
        await self.session.commit()
        await self.session.refresh(agent_session)
        return agent_session

    def _resolve_logical_preset_id(
        self,
        *,
        entity_type: AgentSessionEntity,
        entity_id: uuid.UUID,
        agent_preset_id: uuid.UUID | None,
    ) -> uuid.UUID | None:
        """Resolve the logical preset ID for a session assignment."""
        if entity_type is AgentSessionEntity.AGENT_PRESET:
            return entity_id
        if agent_preset_id is not None:
            return agent_preset_id
        if entity_type is AgentSessionEntity.EXTERNAL_CHANNEL:
            return entity_id
        return None

    async def _validate_preset_version_for_assignment(
        self,
        *,
        entity_type: AgentSessionEntity,
        entity_id: uuid.UUID,
        agent_preset_id: uuid.UUID | None,
        agent_preset_version_id: uuid.UUID | None,
    ) -> uuid.UUID | None:
        """Validate and return the pinned preset version for a session assignment."""
        logical_preset_id = self._resolve_logical_preset_id(
            entity_type=entity_type,
            entity_id=entity_id,
            agent_preset_id=agent_preset_id,
        )
        if logical_preset_id is None:
            if agent_preset_version_id is not None:
                raise TracecatNotFoundError(
                    "Cannot assign a preset version without a preset"
                )
            return None

        preset_service = AgentPresetService(self.session, self.role)
        if not await preset_service.get_preset(logical_preset_id):
            raise TracecatNotFoundError(
                f"Agent preset with ID '{logical_preset_id}' not found"
            )

        if agent_preset_version_id is None:
            return None

        version = await preset_service.resolve_agent_preset_version(
            preset_id=logical_preset_id,
            preset_version_id=agent_preset_version_id,
        )
        return version.id

    async def _resolve_agents_binding_for_preset_version_id(
        self, preset_version_id: uuid.UUID | None
    ) -> dict[str, Any] | None:
        """Resolve the normalized subagent binding for a pinned preset version."""
        if preset_version_id is None:
            return None

        preset_service = AgentPresetService(self.session, self.role)
        version = await preset_service.resolve_agent_preset_version(
            preset_version_id=preset_version_id
        )
        return ResolvedAgentsConfig.model_validate(version.agents).model_dump(
            mode="json"
        )

    async def get_session(
        self,
        session_id: uuid.UUID,
    ) -> AgentSession | None:
        stmt = select(AgentSession).where(
            AgentSession.id == session_id,
            AgentSession.workspace_id == self.workspace_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_legacy_chat(self, session_id: uuid.UUID) -> Chat | None:
        """Get a legacy chat by ID for read-only compatibility."""
        stmt = select(Chat).where(
            Chat.id == session_id,
            Chat.workspace_id == self.workspace_id,
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def session_access(self, agent_session: AgentSession) -> SessionAccess:
        """What the role may do in one session; see ``sessions_access``."""
        return (await self.sessions_access([agent_session]))[agent_session.id]

    async def sessions_access(
        self, sessions: Sequence[AgentSession]
    ) -> dict[uuid.UUID, SessionAccess]:
        """What the role may do in each session, in at most one query.

        A user may act on a session they own; with ``agent:execute`` they may also
        act on a workflow session, an ownerless channel or preset session (one a
        service started, such as a trigger), or one they sent a message in.
        Deciding approvals is acting with ``agent:execute``.
        """
        execute = self.role.scopes is not None and has_scope(
            self.role.scopes, "agent:execute"
        )
        acting = {
            s.id
            for s in sessions
            if is_session_owner(self.role, s.created_by)
            or (
                execute
                and (
                    s.entity_type == AgentSessionEntity.WORKFLOW
                    or (
                        s.entity_type in _SHARED_WHEN_OWNERLESS and s.created_by is None
                    )
                )
            )
        }
        # Only participation can still grant the rest.
        rest = [s.id for s in sessions if s.id not in acting]
        if execute and self.role.user_id is not None and rest:
            result = await self.session.scalars(
                self._authored_session_ids(self.role.user_id)
                .where(AgentSessionHistory.session_id.in_(rest))
                .distinct()
            )
            acting.update(result.all())
        return {
            s.id: SessionAccess(act=s.id in acting, decide=s.id in acting and execute)
            for s in sessions
        }

    @staticmethod
    def _authored_session_ids(user_id: UserID) -> Select[tuple[uuid.UUID]]:
        """Sessions this user sent a message in: what participation means."""
        return select(AgentSessionHistory.session_id).where(
            AgentSessionHistory.author_id == user_id
        )

    async def channel_linked_session_ids(
        self, session_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        """The sessions among ``session_ids`` linked to a channel thread."""
        if not session_ids:
            return set()
        result = await self.session.execute(
            select(AgentSessionThread.session_id).where(
                AgentSessionThread.workspace_id == self.workspace_id,
                AgentSessionThread.session_id.in_(session_ids),
            )
        )
        return set(result.scalars().all())

    async def get_workspace_chat_session_ids(
        self, session_ids: Sequence[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Find sessions whose own type or ancestry requires Workspace Chat."""
        if not session_ids:
            return set()
        ancestry = (
            select(
                AgentSession.id.label("root_id"),
                AgentSession.id,
                AgentSession.entity_type,
                AgentSession.spawned_by_session_id,
                AgentSession.forked_from_session_id,
            )
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.id.in_(session_ids),
            )
            .cte("session_ancestry", recursive=True)
        )
        # UNION deduplicates visited (root, ancestor) pairs, including cycles.
        ancestry = ancestry.union(
            select(
                ancestry.c.root_id,
                AgentSession.id,
                AgentSession.entity_type,
                AgentSession.spawned_by_session_id,
                AgentSession.forked_from_session_id,
            )
            .join(
                ancestry,
                or_(
                    AgentSession.id == ancestry.c.spawned_by_session_id,
                    AgentSession.id == ancestry.c.forked_from_session_id,
                ),
            )
            .where(AgentSession.workspace_id == self.workspace_id)
        )
        result = await self.session.scalars(
            select(ancestry.c.root_id)
            .where(ancestry.c.entity_type == AgentSessionEntity.WORKSPACE_CHAT.value)
            .distinct()
        )
        return set(result.all())

    async def is_legacy_session(self, session_id: uuid.UUID) -> bool:
        """Return whether a session ID belongs to a legacy chat."""
        return await self.get_legacy_chat(session_id) is not None

    async def build_initial_artifact(
        self, agent_session: AgentSession
    ) -> Artifact | None:
        """Build the session's initial chat artifact, if supported."""
        entity_type = AgentSessionEntity(agent_session.entity_type)
        match entity_type:
            case AgentSessionEntity.CASE:
                stmt = select(Case.id, Case.summary, Case.severity, Case.status).where(
                    Case.id == agent_session.entity_id,
                    Case.workspace_id == self.workspace_id,
                )
                result = await self.session.execute(stmt)
                case_row = result.tuples().one_or_none()
                if case_row is None:
                    return None
                case_id, summary, severity, status = case_row
                return ArtifactAdapter.validate_python(
                    {
                        "type": "case",
                        "id": str(case_id),
                        "title": summary,
                        "severity": severity.value,
                        "status": status.value,
                    }
                )
            case AgentSessionEntity.WORKFLOW:
                stmt = select(Workflow.id, Workflow.title, Workflow.status).where(
                    Workflow.id == agent_session.entity_id,
                    Workflow.workspace_id == self.workspace_id,
                )
                result = await self.session.execute(stmt)
                workflow_row = result.tuples().one_or_none()
                if workflow_row is None:
                    return None
                workflow_id, title, status = workflow_row
                return ArtifactAdapter.validate_python(
                    {
                        "type": "workflow",
                        "id": str(workflow_id),
                        "title": title,
                        "color": "#64748b",
                        "isPublished": status == "online",
                    }
                )
            case _:
                return None

    def list_artifacts(self, agent_session: AgentSession) -> list[Artifact]:
        """Return the persisted artifact projection for a session."""
        return artifact_projection.validate_artifacts(
            getattr(agent_session, "artifacts", [])
        )

    async def apply_artifact_side_effects(
        self,
        session_id: uuid.UUID,
        effects: Sequence[ArtifactSideEffect],
    ) -> list[Artifact]:
        """Persist artifact side effects onto the session projection."""
        if not effects:
            agent_session = await self.get_session(session_id)
            if agent_session is None:
                raise TracecatNotFoundError(f"Session {session_id} not found")
            return self.list_artifacts(agent_session)

        stmt = (
            select(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == self.workspace_id,
            )
            # NO KEY UPDATE serializes artifact writers without blocking agent
            # runtime FK checks on history inserts. Refresh a session the
            # caller already loaded so the read-modify-write sees the latest
            # artifacts.
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        agent_session = result.scalar_one_or_none()
        if agent_session is None:
            raise TracecatNotFoundError(f"Session {session_id} not found")

        current_artifacts = self.list_artifacts(agent_session)
        next_artifacts = artifact_projection.apply_artifact_side_effects(
            current_artifacts,
            effects,
        )
        agent_session.artifacts = artifact_projection.serialize_artifacts(
            next_artifacts
        )
        await self.session.commit()
        await self.session.refresh(agent_session)
        return self.list_artifacts(agent_session)

    async def remove_artifact(
        self,
        session_id: uuid.UUID,
        *,
        artifact_type: ArtifactType,
        artifact_id: str,
    ) -> list[Artifact]:
        """Remove one artifact from the persisted session projection."""
        stmt = (
            select(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == self.workspace_id,
            )
            # NO KEY UPDATE serializes artifact writers without blocking agent
            # runtime FK checks on history inserts. Refresh a session the
            # caller already loaded so the read-modify-write sees the latest
            # artifacts.
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(stmt)
        agent_session = result.scalar_one_or_none()
        if agent_session is None:
            raise TracecatNotFoundError(f"Session {session_id} not found")

        current_artifacts = self.list_artifacts(agent_session)
        next_artifacts = artifact_projection.remove_artifact(
            current_artifacts,
            artifact_type=artifact_type,
            artifact_id=artifact_id,
        )
        agent_session.artifacts = artifact_projection.serialize_artifacts(
            next_artifacts
        )
        await self.session.commit()
        await self.session.refresh(agent_session)
        return self.list_artifacts(agent_session)

    async def get_or_create_session(
        self,
        args: AgentSessionCreate,
        *,
        agents_binding: ResolvedAgentsConfig | None = None,
        persist_agents_binding: bool = True,
        trigger_chain: Sequence[uuid.UUID] = (),
        source_wf_exec_id: str | None = None,
        curr_run_id: uuid.UUID | None = None,
        turn_claim_run_id: str | None = None,
    ) -> tuple[AgentSession, bool]:
        """Get an existing session or create a new one.

        Looks up by session ID to find existing sessions.

        Args:
            args: Session creation parameters.
            trigger_chain: The chain a new session is created with. An existing
                session keeps its own.

        Returns:
            Tuple of (AgentSession, created) where created is True if new.
        """
        if args.id is not None:
            existing = await self.get_session(args.id)
            if existing:
                return existing, False
        new_session = await self.create_session(
            args,
            agents_binding=agents_binding,
            persist_agents_binding=persist_agents_binding,
            trigger_chain=trigger_chain,
            source_wf_exec_id=source_wf_exec_id,
            curr_run_id=curr_run_id,
            turn_claim_run_id=turn_claim_run_id,
        )
        return new_session, True

    async def adopt_trigger_chain(
        self, agent_session: AgentSession, trigger_chain: Sequence[uuid.UUID]
    ) -> None:
        """Give an existing session the chain of the triggered run continuing it.

        A workflow agent action can continue a session that an earlier run, a
        person or another trigger created. Its tool calls read the chain from
        the session row, so the session takes the current run's chain: the
        chain names what caused the current turn, so it is replaced, not
        merged. An empty chain (a chat turn, a run no trigger started) leaves
        the row as it is, which errs toward suppressing a trigger rather than
        firing it.
        """
        if self.stage_trigger_chain(agent_session, trigger_chain):
            await self.session.commit()

    def stage_trigger_chain(
        self, agent_session: AgentSession, trigger_chain: Sequence[uuid.UUID]
    ) -> bool:
        """``adopt_trigger_chain`` without the commit, for a caller that commits
        it together with the turn claim. Returns whether the row changed."""
        if not trigger_chain or list(agent_session.trigger_chain) == list(
            trigger_chain
        ):
            return False
        agent_session.trigger_chain = list(trigger_chain)
        self.session.add(agent_session)
        return True

    def stage_source_run(
        self, agent_session: AgentSession, source_wf_exec_id: str | None
    ) -> bool:
        """Record the workflow run continuing a session, without committing.

        A chat turn passes None and leaves the recorded run as it is. Returns
        whether the row changed.
        """
        if (
            source_wf_exec_id is None
            or agent_session.source_wf_exec_id == source_wf_exec_id
        ):
            return False
        agent_session.source_wf_exec_id = source_wf_exec_id
        self.session.add(agent_session)
        return True

    async def list_sessions(
        self,
        *,
        created_by: UserID | None = None,
        filter_created_by_none: bool = False,
        entity_type: AgentSessionEntity | None = None,
        entity_id: uuid.UUID | None = None,
        exclude_entity_types: list[AgentSessionEntity] | None = None,
        spawned_by_session_id: uuid.UUID | None = None,
        forked_from_session_id: uuid.UUID | None = None,
        include_children: bool = False,
        participating: bool = False,
        limit: int = 100,
    ) -> list[AgentSessionRead | ChatReadMinimal]:
        """List agent sessions and read-only legacy chats for the workspace.

        Args:
            created_by: Filter by user who created the session.
            filter_created_by_none: Filter to sessions without a user creator.
            entity_type: Filter by entity type.
            entity_id: Filter by entity ID.
            exclude_entity_types: Entity types to exclude from results.
            spawned_by_session_id: Filter by spawning parent session ID.
            forked_from_session_id: Filter by history source session ID.
            include_children: Include spawned children without a parent filter.
            participating: Only the role's chats: copilot sessions it created, and
                copilot or channel sessions it sent a message in.
            limit: Maximum number of results.

        Returns:
            Agent sessions and legacy chat metadata sorted by creation time.
        """
        viewer_id = self.role.user_id
        if participating and viewer_id is None:
            return []
        # Query AgentSession table
        session_stmt = select(AgentSession).where(
            AgentSession.workspace_id == self.workspace_id
        )
        if created_by is not None:
            session_stmt = session_stmt.where(AgentSession.created_by == created_by)
        elif filter_created_by_none:
            session_stmt = session_stmt.where(AgentSession.created_by.is_(None))
        if entity_type is not None:
            session_stmt = session_stmt.where(
                AgentSession.entity_type == entity_type.value
            )
        if exclude_entity_types:
            session_stmt = session_stmt.where(
                AgentSession.entity_type.notin_(
                    [et.value for et in exclude_entity_types]
                )
            )
        if entity_id is not None:
            session_stmt = session_stmt.where(AgentSession.entity_id == entity_id)
        if spawned_by_session_id is not None:
            session_stmt = session_stmt.where(
                AgentSession.spawned_by_session_id == spawned_by_session_id
            )
        elif not include_children:
            session_stmt = session_stmt.where(
                AgentSession.spawned_by_session_id.is_(None)
            )
        if forked_from_session_id is not None:
            session_stmt = session_stmt.where(
                AgentSession.forked_from_session_id == forked_from_session_id
            )
        if participating:
            assert viewer_id is not None
            authored = self._authored_session_ids(viewer_id)
            session_stmt = session_stmt.where(
                or_(
                    and_(
                        AgentSession.entity_type
                        == AgentSessionEntity.WORKSPACE_CHAT.value,
                        AgentSession.created_by == viewer_id,
                    ),
                    and_(
                        AgentSession.entity_type.in_(
                            [
                                AgentSessionEntity.WORKSPACE_CHAT.value,
                                AgentSessionEntity.EXTERNAL_CHANNEL.value,
                            ]
                        ),
                        AgentSession.id.in_(authored),
                    ),
                )
            )
        # Bound query cost at the database layer; we still merge+sort below.
        session_stmt = session_stmt.order_by(AgentSession.created_at.desc()).limit(
            limit
        )

        session_result = await self.session.execute(session_stmt)
        sessions = list(session_result.scalars().all())

        legacy_chats: list[Chat] = []
        if (
            spawned_by_session_id is None
            and forked_from_session_id is None
            and not filter_created_by_none
        ):
            chat_stmt = select(Chat).where(Chat.workspace_id == self.workspace_id)
            if created_by is not None:
                chat_stmt = chat_stmt.where(Chat.user_id == created_by)
            if participating:
                chat_stmt = chat_stmt.where(
                    Chat.user_id == viewer_id,
                    Chat.entity_type == AgentSessionEntity.WORKSPACE_CHAT.value,
                )
            if entity_type is not None:
                chat_stmt = chat_stmt.where(Chat.entity_type == entity_type.value)
            if exclude_entity_types:
                chat_stmt = chat_stmt.where(
                    Chat.entity_type.notin_([et.value for et in exclude_entity_types])
                )
            if entity_id is not None:
                chat_stmt = chat_stmt.where(Chat.entity_id == entity_id)
            chat_stmt = chat_stmt.order_by(Chat.created_at.desc()).limit(limit)
            chat_result = await self.session.execute(chat_stmt)
            legacy_chats = list(chat_result.scalars().all())

        readonly_ids: set[uuid.UUID] = set()
        if not await is_workspace_chat_entitled(self.session, self.role):
            readonly_ids = await self.get_workspace_chat_session_ids(
                [s.id for s in sessions]
            )
        access = await self.sessions_access(sessions)
        linked_ids = await self.channel_linked_session_ids([s.id for s in sessions])
        items: list[AgentSessionRead | ChatReadMinimal] = [
            build_session_read(
                s,
                self.role,
                readonly=s.id in readonly_ids,
                access=access[s.id],
                channel_linked=s.id in linked_ids,
            )
            for s in sessions
        ]
        items.extend(
            ChatReadMinimal.model_validate(chat, from_attributes=True)
            for chat in legacy_chats
        )
        items.sort(key=lambda item: item.created_at, reverse=True)
        return items[:limit]

    @audit_log(resource_type="agent_session", action="update")
    async def update_session(
        self,
        agent_session: AgentSession,
        *,
        params: AgentSessionUpdate,
    ) -> AgentSession:
        """Update an agent session.

        Args:
            agent_session: The AgentSession model to update.
            params: Fields to update.

        Returns:
            The updated AgentSession.
        """
        if (
            "backend_id" in params.model_fields_set
            and params.backend_id != agent_session.backend_id
        ):
            raise TracecatValidationError("Start a new chat to change its backend")
        if (
            "harness_type" in params.model_fields_set
            and params.harness_type != agent_session.harness_type
        ):
            raise TracecatValidationError("Start a new chat to change its backend")
        set_fields = params.model_dump(exclude_unset=True)
        preset_id_updated = "agent_preset_id" in set_fields
        version_id_updated = "agent_preset_version_id" in set_fields
        requested_preset_id = set_fields.pop(
            "agent_preset_id", agent_session.agent_preset_id
        )
        requested_version_id = set_fields.pop(
            "agent_preset_version_id", agent_session.agent_preset_version_id
        )
        if "mcp_integrations" in set_fields:
            await self._validate_session_mcp_integrations(
                set_fields["mcp_integrations"]
            )

        if preset_id_updated or version_id_updated:
            try:
                entity_type = AgentSessionEntity(agent_session.entity_type)
            except (TypeError, ValueError) as e:
                raise TracecatValidationError(
                    "Cannot update preset assignment for a session with an invalid entity type"
                ) from e
            logical_preset_id = self._resolve_logical_preset_id(
                entity_type=entity_type,
                entity_id=agent_session.entity_id,
                agent_preset_id=requested_preset_id,
            )
            if logical_preset_id is None:
                agent_session.agent_preset_id = None
                agent_session.agent_preset_version_id = None
                agent_session.agents_binding = None
            else:
                if preset_id_updated and (
                    requested_preset_id != agent_session.agent_preset_id
                ):
                    pinned_version_id = (
                        await self._validate_preset_version_for_assignment(
                            entity_type=entity_type,
                            entity_id=agent_session.entity_id,
                            agent_preset_id=requested_preset_id,
                            agent_preset_version_id=(
                                requested_version_id if version_id_updated else None
                            ),
                        )
                    )
                elif version_id_updated and requested_version_id is None:
                    pinned_version_id = None
                elif version_id_updated:
                    pinned_version_id = (
                        await self._validate_preset_version_for_assignment(
                            entity_type=entity_type,
                            entity_id=agent_session.entity_id,
                            agent_preset_id=requested_preset_id,
                            agent_preset_version_id=requested_version_id,
                        )
                    )
                else:
                    pinned_version_id = requested_version_id
                agent_session.agent_preset_id = logical_preset_id
                agent_session.agent_preset_version_id = pinned_version_id
                agent_session.agents_binding = (
                    await self._resolve_agents_binding_for_preset_version_id(
                        pinned_version_id
                    )
                )

        # Update remaining fields if provided
        for field, value in set_fields.items():
            setattr(agent_session, field, value)
        self.session.add(agent_session)
        await self.session.commit()
        await self.session.refresh(agent_session)

        return agent_session

    @audit_log(resource_type="agent_session", action="delete")
    async def delete_session(
        self,
        agent_session: AgentSession,
    ) -> None:
        """Delete an agent session and its history.

        The session's backend, when installed, prepares the delete in its
        transaction and may clean up its own state once it commits.

        Args:
            agent_session: The AgentSession model to delete.
        """
        session_id = agent_session.id
        backend = find_agent_backend(agent_session.backend_id)
        cleanup = (
            None
            if backend is None
            else await backend.prepare_delete(
                SessionDeleteContext(
                    db=self.session, session=agent_session, role=self.role
                )
            )
        )
        await self.session.delete(agent_session)

        async def commit_and_clean_up() -> None:
            await self.session.commit()
            if cleanup is not None:
                await _run_session_cleanup(cleanup, session_id)

        # Cancellation must not interrupt a commit PostgreSQL may already have
        # accepted, or skip the cleanup after it.
        await rejoin_future_on_cancel(asyncio.ensure_future(commit_and_clean_up()))

    async def update_last_stream_id(
        self,
        agent_session: AgentSession,
        last_stream_id: str | None,
    ) -> AgentSession:
        """Update the last stream ID for an agent session.

        Args:
            agent_session: The agent session to update.
            last_stream_id: The Redis stream ID to store, or None to clear it.

        Returns:
            The updated AgentSession.
        """
        agent_session.last_stream_id = last_stream_id
        self.session.add(agent_session)
        await self.session.commit()
        await self.session.refresh(agent_session)
        return agent_session

    async def clear_turn_pointers(
        self,
        session_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        claim_run_id: str | None = None,
    ) -> None:
        """Clear the active-turn pointers with a compare-and-clear update.

        Nulls ``curr_run_id``, ``active_stream_id``, and ``turn_claim_run_id``
        only while the session still points at ``run_id`` (and, when
        ``claim_run_id`` is provided and ``turn_claim_run_id`` is set on the
        row, only while ``turn_claim_run_id == claim_run_id``). The compare
        guards against a newer turn that already overwrote these pointers: a
        stale terminal must not clear the live turn's state. Nulling
        ``curr_run_id`` is what flips the mid-turn DB filter off (final rows
        become visible) and makes reconnect resolve to NONE -> 204.
        """
        where_clauses = [
            AgentSession.id == session_id,
            AgentSession.workspace_id == self.workspace_id,
            AgentSession.curr_run_id == run_id,
        ]
        if claim_run_id is not None:
            where_clauses.append(
                or_(
                    AgentSession.turn_claim_run_id.is_(None),
                    AgentSession.turn_claim_run_id == claim_run_id,
                )
            )
        stmt = (
            update(AgentSession)
            .where(*where_clauses)
            .values(
                curr_run_id=None,
                active_stream_id=None,
                reserved_run_id=None,
                reserved_at=None,
                turn_claim_run_id=None,
            )
            .returning(AgentSession.id)
        )
        cleared = await self.session.scalar(stmt)
        await self.session.commit()
        if cleared is not None:
            await publish_session_event(
                workspace_id=self.workspace_id,
                session_id=session_id,
                type=SessionFeedEventType.RUN_FINISHED,
                run_id=run_id,
            )

    async def finalize_turn(
        self,
        session_id: uuid.UUID,
        run_id: uuid.UUID,
        *,
        active_stream_id: uuid.UUID | None,
        claim_run_id: str | None = None,
    ) -> None:
        """Publish terminal DB state, then close the captured Redis stream.

        When this method returns, this run no longer owns the session's active
        pointers and its captured stream contains ``END``. Both operations are
        retry-safe: the database update is compare-and-clear by ``run_id`` (and
        ``turn_claim_run_id`` when set), and clients tolerate duplicate
        terminal stream markers.

        Args:
            session_id: Agent session being finalized.
            run_id: Run that is relinquishing ownership of the active pointers.
            active_stream_id: Stream captured by that run before pointer cleanup.
            claim_run_id: Temporal workflow run ID that claimed the active turn,
                used to fence cleanup when ``turn_claim_run_id`` is set.
        """
        await self.clear_turn_pointers(session_id, run_id, claim_run_id=claim_run_id)
        stream = await AgentStream.new(
            workspace_id=self.workspace_id,
            session_id=session_id,
            stream_id=active_stream_id,
        )
        await stream.done()

    async def append_cancelled_marker(
        self,
        session_id: uuid.UUID,
        *,
        reason: str | None = None,
        interrupted_tool_call_ids: list[str] | None = None,
        curr_run_id: uuid.UUID | None = None,
    ) -> None:
        """Persist a turn-cancelled marker row into the session history.

        The marker renders as the "stopped by user" divider in the chat
        timeline after a reload; the live turn gets the equivalent signal from
        the ``cancelled`` stream event. It is not an SDK transcript line, so
        history hydration must skip it (see ``get_session_history_data``).

        ``interrupted_tool_call_ids`` carries the tool calls the interrupt
        aborted mid-flight so reloads can render them as "interrupted" instead
        of surfacing SDK abort artifacts as tool errors.

        ``curr_run_id`` pins the marker to the cancelled run. Callers that
        know their run id (the workflow) must pass it: the session row's
        ``curr_run_id`` may already point at a newer turn by the time the
        cancelled workflow finalizes, which would tag the marker to the wrong
        run and hide it while that turn is mid-flight.
        """
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")

        content: dict[str, Any] = {
            "type": "cancelled",
            "reason": reason or "user_cancel",
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        if interrupted_tool_call_ids:
            content["tool_call_ids"] = list(interrupted_tool_call_ids)
        history_payload = prepare_session_history(content)
        # Tag with the active run id like other mid-turn rows so the marker
        # stays hidden from DB reloads until terminal cleanup reveals it
        # together with the rest of the turn.
        self.session.add(
            AgentSessionHistory(
                session_id=session_id,
                workspace_id=self.workspace_id,
                content=history_payload.content,
                raw_session_line=history_payload.raw_session_line,
                kind=MessageKind.CANCELLED.value,
                curr_run_id=curr_run_id
                if curr_run_id is not None
                else agent_session.curr_run_id,
            )
        )
        await self.session.commit()

    async def clear_active_turn(
        self,
        session_id: uuid.UUID,
        *,
        expected_stream_id: uuid.UUID,
    ) -> None:
        """Clear active-turn pointers on turn-startup failure (compare-and-clear).

        The workflow never started, so we drop the pointers optimistically
        written by ``run_turn``. Compare on ``active_stream_id`` (minted per turn
        at the HTTP layer) so a newer turn that already overwrote these pointers
        between our optimistic write and this cleanup is not clobbered: turns are
        not serialized, so a concurrent turn can pin its own pointers in that
        window. Only clear while the session still points at our stream id.
        """
        run_id = await self.session.scalar(
            select(AgentSession.curr_run_id).where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.active_stream_id == expected_stream_id,
            )
        )
        # Pin the run read above, so the published run is the one this clears.
        run_matches = (
            AgentSession.curr_run_id.is_(None)
            if run_id is None
            else AgentSession.curr_run_id == run_id
        )
        stmt = (
            update(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.active_stream_id == expected_stream_id,
                run_matches,
            )
            .values(
                curr_run_id=None,
                active_stream_id=None,
                reserved_run_id=None,
                reserved_at=None,
                turn_claim_run_id=None,
            )
            .returning(AgentSession.id)
        )
        cleared = await self.session.scalar(stmt)
        await self.session.commit()
        if cleared is not None and run_id is not None:
            await publish_session_event(
                workspace_id=self.workspace_id,
                session_id=session_id,
                type=SessionFeedEventType.RUN_FINISHED,
                run_id=run_id,
            )

    # =========================================================================
    # Session History Management (for Claude SDK session persistence)
    # =========================================================================

    async def load_session_history(
        self,
        session_id: uuid.UUID,
    ) -> SessionHistoryData | None:
        """Load session history for resume.

        Reconstructs the SDK session JSONL from stored history entries.
        Returns None if no history exists or no sdk_session_id is set.

        For forked sessions, loads captured source history
        and sets is_fork=True so the runtime uses fork_session=True with the SDK.

        The sdk_session_id is stored on the AgentSession model. Rows that need
        a JSONB-safe projection retain exact JSONL bytes for SDK resume.

        Args:
            session_id: The session UUID.

        Returns:
            SessionHistoryData with sdk_session_id and reconstructed JSONL,
            or None if no history found or sdk_session_id not set.
        """
        # First get the AgentSession to check for fork and retrieve sdk_session_id
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            return None

        # For forked sessions, only fork on the first turn (when child has no sdk_session_id yet)
        # On subsequent turns, child has its own sdk_session_id and should resume normally
        is_fork = False
        if (
            agent_session.forked_from_session_id is not None
            and agent_session.sdk_session_id is None
        ):
            is_fork = True
            fork_source = await self.get_session(agent_session.forked_from_session_id)
            if fork_source is None:
                logger.warning(
                    "Forked session references non-existent source",
                    session_id=session_id,
                    forked_from_session_id=agent_session.forked_from_session_id,
                )
                return None
            # Use the captured source identity and bounded source history.
            source_session = fork_source
            source_session_id = agent_session.forked_from_session_id
        else:
            source_session = agent_session
            source_session_id = session_id

        sdk_session_id = (
            agent_session.forked_from_sdk_session_id
            if is_fork
            else source_session.sdk_session_id
        )
        if not sdk_session_id:
            logger.debug(
                "No sdk_session_id on session (new session)",
                session_id=source_session_id,
            )
            return None

        # Load history entries from source session
        stmt = (
            select(AgentSessionHistory)
            .where(
                AgentSessionHistory.session_id == source_session_id,
            )
            .order_by(AgentSessionHistory.surrogate_id)
        )
        if is_fork:
            if agent_session.forked_from_history_id is None:
                return None
            stmt = stmt.where(
                AgentSessionHistory.surrogate_id <= agent_session.forked_from_history_id
            )
        result = await self.session.execute(stmt)
        history_entries = list(result.scalars().all())

        if not history_entries:
            logger.warning(
                "sdk_session_id set but no history entries",
                session_id=source_session_id,
                sdk_session_id=sdk_session_id,
            )
            return None

        # Reconstruct JSONL from model-visible history entries. Internal rows are
        # stored for debugging/UI filtering but should not be fed back into Claude
        # on later resumes.
        lines: list[str] = []
        included_uuids: set[str] = set()
        # Internal and continuation rows left out of the rebuilt transcript.
        dropped_uuids: set[str] = set()
        last_visible_uuid: str | None = None
        last_visible_type: object = None
        # A hidden meta prompt right after an assistant row, held until the
        # next visible row shows whether the model answered it.
        held_meta: SessionHistoryContent | None = None

        def append_line(content: dict[str, Any], raw_line: str | None) -> None:
            nonlocal last_visible_uuid, last_visible_type
            parent_uuid = content.get("parentUuid")
            if (
                isinstance(parent_uuid, str)
                and parent_uuid not in included_uuids
                and last_visible_uuid is not None
            ):
                content = {**content, "parentUuid": last_visible_uuid}
                raw_line = None

            if (line_uuid := session_line_uuid(content)) is not None:
                included_uuids.add(line_uuid)
                last_visible_uuid = line_uuid
            last_visible_type = content.get("type")

            lines.append(
                raw_line
                if raw_line is not None
                else orjson.dumps(content).decode("utf-8")
            )

        for entry in history_entries:
            # Cancelled markers are UI-only timeline rows, not SDK transcript
            # lines - feeding one into the rebuilt JSONL would corrupt resume.
            if entry.kind == MessageKind.CANCELLED.value:
                continue

            history_content = _session_history_content(entry)
            if history_content is None:
                continue
            content = history_content.content

            line_uuid = session_line_uuid(content)
            if is_display_only_session_line(content):
                continue
            if entry.kind == MessageKind.INTERNAL.value and not (
                is_model_context_session_line(content)
            ):
                if (
                    held_meta is None
                    and last_visible_type == "assistant"
                    and content.get("type") == "user"
                    and is_meta_session_line(content)
                ):
                    # After a stream dies mid-response, Claude Code keeps the
                    # completed blocks and asks the model to resume with a
                    # hidden prompt. Dropping it would leave two adjacent
                    # assistant messages, which the provider can reject.
                    held_meta = history_content
                    continue
                if line_uuid is not None:
                    dropped_uuids.add(line_uuid)
                continue

            # A held meta prompt that no assistant row answers is dropped before
            # the continuation filter, so rows descending from it stay hidden.
            if held_meta is not None and content.get("type") != "assistant":
                if (held_uuid := session_line_uuid(held_meta.content)) is not None:
                    dropped_uuids.add(held_uuid)
                held_meta = None

            if mark_hidden_continuation(content, dropped_uuids, internal_row=False):
                continue

            if held_meta is not None:
                append_line(held_meta.content, held_meta.raw_line)
                held_meta = None

            append_line(content, history_content.raw_line)

        if not lines:
            logger.warning(
                "sdk_session_id set but no model-visible history entries",
                session_id=source_session_id,
                sdk_session_id=sdk_session_id,
            )
            return None

        sdk_session_data = "\n".join(lines)

        return SessionHistoryData(
            sdk_session_id=sdk_session_id,
            sdk_session_data=sdk_session_data,
            is_fork=is_fork,
        )

    async def get_session_history(
        self,
        session_id: uuid.UUID,
    ) -> list[AgentSessionHistory]:
        """Get all history entries for a session.

        Args:
            session_id: The session UUID.

        Returns:
            List of AgentSessionHistory entries ordered by surrogate_id.
        """
        stmt = (
            select(AgentSessionHistory)
            .where(
                AgentSessionHistory.session_id == session_id,
            )
            .order_by(AgentSessionHistory.surrogate_id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def is_first_prompt_for_session(self, session_id: uuid.UUID) -> bool:
        """Check whether this session has any persisted local history yet."""
        if (cached := self._first_prompt_cache.get(session_id)) is not None:
            return cached
        stmt = (
            select(AgentSessionHistory.id)
            .where(
                AgentSessionHistory.workspace_id == self.workspace_id,
                AgentSessionHistory.session_id == session_id,
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        is_first = result.scalar_one_or_none() is None
        self._first_prompt_cache[session_id] = is_first
        return is_first

    async def _read_admission_flags(self, session_id: uuid.UUID) -> tuple[bool, bool]:
        """Read ``(has_pending_approvals, is_first_prompt)`` in one round trip."""
        stmt = select(
            exists().where(
                Approval.workspace_id == self.workspace_id,
                Approval.session_id == session_id,
                Approval.status == ApprovalStatus.PENDING,
            ),
            ~exists().where(
                AgentSessionHistory.workspace_id == self.workspace_id,
                AgentSessionHistory.session_id == session_id,
            ),
        )
        has_pending, is_first = (await self.session.execute(stmt)).one()
        return bool(has_pending), bool(is_first)

    async def get_feed_snapshot(
        self, session_id: uuid.UUID
    ) -> SessionFeedSnapshot | None:
        """Read the run state a feed reader starts from, or None if no session."""
        row = (
            await self.session.execute(
                select(AgentSession.curr_run_id, AgentSession.active_stream_id).where(
                    AgentSession.id == session_id,
                    AgentSession.workspace_id == self.workspace_id,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        paused = row.curr_run_id is not None and await self.has_pending_approvals(
            session_id
        )
        return SessionFeedSnapshot(
            run_id=row.curr_run_id, stream_id=row.active_stream_id, paused=paused
        )

    async def has_pending_approvals(self, session_id: uuid.UUID) -> bool:
        """Return whether the session has pending approval decisions."""
        stmt = (
            select(Approval.id)
            .where(
                Approval.workspace_id == self.workspace_id,
                Approval.session_id == session_id,
                Approval.status == ApprovalStatus.PENDING,
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def _existing_user_id(self, user_id: uuid.UUID | None) -> uuid.UUID | None:
        """Return ``user_id`` only when it can satisfy Approval.approved_by."""
        if user_id is None:
            return None
        stmt = select(User).where(cast(Any, User.id) == user_id)
        result = await self.session.execute(stmt)
        user = result.scalar_one_or_none()
        return user.id if user else None

    async def prepare_auto_title(
        self,
        agent_session: AgentSession,
        user_prompt: str,
        *,
        expected_title: str,
    ) -> AutoTitlePlan | None:
        """Check auto-title eligibility and resolve the LLM target using ``self.session``.

        Callers should exit their ``with_session`` block to release the database
        connection before passing the returned plan to ``complete_auto_title``.
        """
        return await resolve_auto_title_plan(
            session=self.session,
            role=self.role,
            agent_session=agent_session,
            user_prompt=user_prompt,
            expected_title=expected_title,
        )

    async def persist_auto_title(
        self,
        *,
        session_id: uuid.UUID,
        entity_type: str,
        prompt_length: int,
        expected_title: str,
        new_title: str,
        used_fallback: bool,
    ) -> str | None:
        """Persist ``new_title`` with a compare-and-set guard on ``expected_title``."""
        return await persist_auto_title(
            session=self.session,
            workspace_id=self.workspace_id,
            session_id=session_id,
            entity_type=entity_type,
            prompt_length=prompt_length,
            expected_title=expected_title,
            new_title=new_title,
            used_fallback=used_fallback,
        )

    def _is_workspace_admin(self) -> bool:
        """Return whether the caller holds both ``workspace:update`` and ``agent:execute``."""
        return (
            self.role.scopes is not None
            and has_scope(self.role.scopes, "workspace:update")
            and has_scope(self.role.scopes, "agent:execute")
        )

    def _can_edit_builder_sessions(self) -> bool:
        """Return whether the caller holds ``agent:update`` to edit builder chats."""
        return self.role.scopes is not None and has_scope(
            self.role.scopes, "agent:update"
        )

    async def _can_retitle_session(self, agent_session: AgentSession) -> bool:
        """Enforce workspace-admin permission, builder scope, and entitlement checks."""
        if not self._is_workspace_admin():
            return False
        if (
            agent_session.entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER.value
            and not self._can_edit_builder_sessions()
        ):
            return False
        if agent_session.entity_type == AgentSessionEntity.WORKSPACE_CHAT.value:
            return await is_workspace_chat_entitled(self.session, self.role)
        return True

    async def list_broken_title_sessions(
        self,
        *,
        limit: int = 500,
    ) -> list[tuple[uuid.UUID, str]]:
        """Return ``(session_id, title)`` pairs for all workspace sessions with broken titles.

        Requires org or workspace admin (``workspace:update``) and includes
        teammates' chats. Skips spawned child sessions, internal
        workflow/approval sessions, builder sessions when the caller lacks
        ``agent:update``, workspace-chat sessions when unentitled, and sessions
        with no persisted history rows.
        """
        if not self._is_workspace_admin():
            return []

        excluded_entity_types = [
            AgentSessionEntity.WORKFLOW.value,
            AgentSessionEntity.APPROVAL.value,
        ]
        if not self._can_edit_builder_sessions():
            excluded_entity_types.append(AgentSessionEntity.AGENT_PRESET_BUILDER.value)
        if not await is_workspace_chat_entitled(self.session, self.role):
            excluded_entity_types.append(AgentSessionEntity.WORKSPACE_CHAT.value)

        has_history = exists(
            select(1).where(
                AgentSessionHistory.session_id == AgentSession.id,
                AgentSessionHistory.workspace_id == self.workspace_id,
            )
        )
        stmt = (
            select(AgentSession.id, AgentSession.title)
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.spawned_by_session_id.is_(None),
                AgentSession.entity_type.notin_(excluded_entity_types),
                has_history,
            )
            .order_by(AgentSession.created_at.desc())
        )
        result = await self.session.execute(stmt)
        candidates: list[tuple[uuid.UUID, str]] = []
        for session_id, title in result.tuples().all():
            if is_broken_session_title(title):
                candidates.append((session_id, title))
                if len(candidates) >= limit:
                    break
        return candidates

    async def extract_title_prompt_for_session(
        self,
        session_id: uuid.UUID,
    ) -> str | None:
        """Extract user prompt text from persisted session history for title generation.

        Returns the first non-empty user prompt; when it is very short (under
        20 characters), concatenates up to the first three user prompts so the
        model has enough context to produce a meaningful title.
        """
        messages = await self.list_messages(
            session_id,
            kinds=[MessageKind.CHAT_MESSAGE],
            include_active=False,
            with_authors=False,
            name_linked_senders=False,
        )
        prompts: list[str] = []
        for chat_message in messages:
            if chat_message.channel_message is not None:
                text = chat_message.channel_message.summary_text().strip()
                if text:
                    prompts.append(text)
            elif isinstance(chat_message.message, UserMessage):
                content = chat_message.message.content
                if isinstance(content, str):
                    text = content.strip()
                else:
                    parts = [
                        block.text.strip()
                        for block in content
                        if isinstance(block, TextBlock) and block.text.strip()
                    ]
                    text = "\n".join(parts).strip()
                if text:
                    prompts.append(text)
            if len(prompts) >= 3:
                break
            if len(prompts) == 1 and len(prompts[0]) >= 20:
                break

        if not prompts:
            return None
        combined = "\n".join(prompts).strip()
        return combined[:TITLE_PROMPT_MAX_CHARS] if combined else None

    async def retitle_broken_session(
        self,
        session_id: uuid.UUID,
        *,
        expected_title: str,
    ) -> Literal["renamed", "skipped", "failed"]:
        """Regenerate a meaningful title for a single session if still broken.

        Uses compare-and-set on ``expected_title`` so concurrent manual renames
        are never overwritten, and rejects regenerated titles that are still
        broken.
        """
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            return "skipped"
        if not await self._can_retitle_session(agent_session):
            return "skipped"
        if agent_session.title != expected_title or not is_broken_session_title(
            agent_session.title
        ):
            return "skipped"

        prompt = await self.extract_title_prompt_for_session(session_id)
        if not prompt:
            return "skipped"

        service_role = build_auto_title_service_role(self.role)
        try:
            new_title = await generate_session_title(
                user_prompt=prompt,
                session=self.session,
                role=service_role,
                agent_session_id=session_id,
            )
        except AUTO_TITLE_EXPECTED_ERRORS as e:
            logger.warning(
                "session_retitle_failure",
                session_id=str(session_id),
                error=str(e),
                error_type=type(e).__name__,
            )
            return "failed"

        if (
            not new_title
            or new_title == expected_title
            or is_broken_session_title(new_title)
        ):
            return "skipped"

        try:
            result = await self.session.execute(
                update(AgentSession)
                .where(
                    AgentSession.id == session_id,
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.title == expected_title,
                )
                .values(title=new_title)
                .returning(AgentSession.id)
            )
            await self.session.commit()
        except SQLAlchemyError as e:
            await self.session.rollback()
            logger.warning(
                "session_retitle_failure",
                session_id=str(session_id),
                error=str(e),
                error_type=type(e).__name__,
            )
            return "failed"

        if result.scalar_one_or_none() is None:
            return "skipped"
        return "renamed"

    # =========================================================================
    # Chat / Message Turn Operations
    # =========================================================================

    async def ensure_display_only_user_messages(
        self,
        session_id: uuid.UUID,
        messages: Sequence[str],
    ) -> None:
        """Persist idempotent UI-only user messages outside model history.

        These rows let an integration present source material as ordinary chat
        bubbles without sending each bubble as a separate model turn. Their
        structural marker keeps them out of Claude SDK resume history.

        Args:
            session_id: Session receiving the display-only messages.
            messages: Ordered raw text shown in the user bubbles.

        Raises:
            TracecatNotFoundError: If the session is unavailable in this workspace.
        """
        if not messages:
            return
        if await self.get_session(session_id) is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")

        # Derive stable row and message IDs from their session-relative order so
        # activity retries reuse the same display history instead of duplicating it.
        rows = [
            {
                "id": uuid.uuid5(session_id, f"display-message:{index}"),
                "session_id": session_id,
                "workspace_id": self.workspace_id,
                "content": {
                    "type": "user",
                    "uuid": str(
                        uuid.uuid5(session_id, f"display-message-line:{index}")
                    ),
                    DISPLAY_ONLY_SESSION_LINE_FLAG: True,
                    "message": {"role": "user", "content": content},
                },
                "kind": MessageKind.CHAT_MESSAGE.value,
                "curr_run_id": None,
            }
            for index, content in enumerate(messages)
        ]
        statement = (
            insert(AgentSessionHistory)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[AgentSessionHistory.id])
        )
        await self.session.execute(statement)
        await self.session.commit()

    async def prepare_new_turn(
        self,
        session_id: uuid.UUID,
        prompt: str,
        *,
        config: AgentConfig | None = None,
        caller_run_id: uuid.UUID | None = None,
        holder_ended: Callable[[AgentSession], Awaitable[bool]] | None = None,
    ) -> PreparedAgentTurn:
        """Prepare a new turn for a caller-owned Temporal workflow.

        This is the non-dispatching counterpart to ``run_turn``. It builds the
        same session configuration and persists the run pointers, but leaves
        child-workflow execution to the caller. Reusing persisted pointers makes
        an activity retry after commit return the same workflow identity.

        Args:
            session_id: The session to run the turn in.
            prompt: The user prompt for the turn.
            config: The turn's agent configuration, for callers that own it,
                such as workflow agent actions. Built from the session when
                omitted.
            caller_run_id: The run ID this caller reserves, for callers that
                do not serialize their turns per session, such as workflow
                agent actions. The session is admitted only while no other
                run holds it, and a retry adopts this caller's own run. When
                omitted, the caller serializes its turns and any persisted run
                is adopted.
            holder_ended: With ``caller_run_id``, decides whether another run
                that holds the session has ended for good. Called under the
                row lock with the locked session; when it returns True, this
                caller takes the session over.

        Raises:
            TracecatConflictError: If ``caller_run_id`` is given and another
                run holds the session.
        """
        if caller_run_id is not None:
            # Lock the row until the reservation commits, so concurrent
            # callers cannot both see the session idle. Refresh any copy
            # loaded earlier, so this admission and the reservation below
            # both read the row as locked.
            locked = await self.session.scalar(
                select(AgentSession)
                .where(
                    AgentSession.id == session_id,
                    AgentSession.workspace_id == self.workspace_id,
                )
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
            if locked is not None and locked.curr_run_id not in (None, caller_run_id):
                if holder_ended is None or not await holder_ended(locked):
                    raise TracecatConflictError("This chat already has an active turn")
                # Its run will never release the session, so take it over.
                locked.curr_run_id = None
                locked.active_stream_id = None
                locked.turn_claim_run_id = None
        agent_session = await self.validate_turn_request(
            session_id,
            BasicChatRequest(message=prompt),
            resume_prepared_turn=True,
        )
        backend = get_agent_backend(
            agent_session.backend_id, harness_type=agent_session.harness_type
        )
        # The caller runs the turn as its own child and reads the result.
        if not backend.caller_owned_turns:
            raise TracecatValidationError(
                "This backend does not support caller-owned workflows"
            )
        session_config = (
            contextlib.nullcontext(config)
            if config is not None
            else self._build_agent_config(agent_session)
        )
        async with session_config as agent_config:
            adopted_run = agent_session.curr_run_id is not None
            run_id = agent_session.curr_run_id or caller_run_id or uuid.uuid4()
            # Reuse a stream only with the run it belongs to.
            adopted_stream = (
                agent_session.active_stream_id
                if agent_session.curr_run_id is not None
                else None
            )
            stream_id = adopted_stream or uuid.uuid4()
            prepared_turn = PreparedAgentTurn(
                prompt=prompt,
                session_id=session_id,
                run_id=run_id,
                active_stream_id=stream_id,
                config=agent_config,
                title=agent_session.title,
                entity_type=AgentSessionEntity(agent_session.entity_type),
                entity_id=agent_session.entity_id,
                tools=agent_session.tools,
                agent_preset_id=agent_session.agent_preset_id,
                agent_preset_version_id=agent_session.agent_preset_version_id,
                backend_id=agent_session.backend_id,
                harness_type=agent_session.harness_type,
            )

            agent_session.curr_run_id = run_id
            agent_session.active_stream_id = stream_id
            agent_session.last_error = None
            if not adopted_run:
                agent_session.turn_claim_run_id = None
            self.session.add(agent_session)
            # The caller's child start has no deadline, so recovery must never
            # tombstone this run, even one adopted from a direct dispatch. The
            # row was read without a lock: clear only while this run owns it,
            # so a newer reservation keeps its marker.
            await self.session.execute(
                update(AgentSession)
                .where(
                    AgentSession.id == session_id,
                    AgentSession.workspace_id == self.workspace_id,
                    AgentSession.curr_run_id == run_id,
                )
                .values(reserved_run_id=None, reserved_at=None)
            )
            await self.session.commit()

        return prepared_turn

    async def run_turn(
        self,
        session_id: uuid.UUID,
        request: ChatRequest | ContinueRunRequest | BasicChatRequest,
        *,
        active_stream_id: uuid.UUID | None = None,
        is_first_prompt: bool | None = None,
        validated_session: AgentSession | None = None,
    ) -> ChatResponse | None:
        """Run a session turn through its registered backend.

        This method prepares the chat turn and delegates durable execution to
        the agent backend.

        Args:
            session_id: The ID of the session.
            active_stream_id: Per-turn stream id minted by the HTTP layer. Pinned
                into the workflow input and onto the session row so the producer
                and reader share the same per-turn Redis key. Defaults to a freshly
                minted id for callers that don't manage their own stream.
            is_first_prompt: Whether the session had no history before this turn.
                When omitted, the service queries history for direct callers.
            validated_session: Session already returned by
                ``validate_turn_request`` for this request in the same DB
                session. When provided, skips repeating the session, approval,
                and entitlement lookups.
            request: Either a ChatRequest (start) or ContinueRunRequest (continue).

        Returns:
            ChatResponse when starting a new turn or continuing with approvals
            (the continuation response carries the rotated ``active_stream_id``).
            None only for a no-op continuation whose approvals are already
            resolved.

        Raises:
            TracecatNotFoundError: If the session is not found.
            ValueError: If the request/entity type is unsupported.
        """
        workspace_id = self.role.workspace_id
        if workspace_id is None:
            raise ValueError("Workspace ID is required")

        if validated_session is not None:
            if (
                validated_session.id != session_id
                or validated_session.workspace_id != workspace_id
            ):
                raise ValueError(
                    f"validated_session ({validated_session.id}, workspace "
                    f"{validated_session.workspace_id}) does not match "
                    f"session_id ({session_id}) / workspace_id ({workspace_id})"
                )
            agent_session = validated_session
        else:
            agent_session = await self.validate_turn_request(
                session_id=session_id,
                request=request,
            )

        # Parse request to extract user prompt
        user_prompt: str | None = None
        request_instructions: str | None = None
        page_context: ChatPageContext | None = None
        prompt_message_id: str | None = None
        is_continuation = False
        origin = UserMessageOrigin.TRACECAT
        author_id: uuid.UUID | None = None

        match request:
            case ContinueRunRequest():
                is_continuation = True
            case VercelChatRequest(message=ui_message):
                page_context = request.page_context
                # validate_turn_request let a Retry through only for a message
                # the session received from its channel.
                if (retried := _retried_channel_message(ui_message)) is not None:
                    origin = UserMessageOrigin.CHANNEL
                    author_id = await self._retried_channel_message_author(
                        agent_session, retried
                    )
                user_prompt = _extract_vercel_user_prompt(ui_message)
                if user_prompt is None:
                    raise ValueError(
                        "VercelChatRequest contained no supported text parts"
                    )
                prompt_message_id = ui_message.id
            case BasicChatRequest(message=prompt, instructions=instructions):
                user_prompt = prompt
                request_instructions = instructions
            case _:
                raise ValueError(f"Unsupported request type: {type(request)}")

        if user_prompt is not None:
            logger.info("Received user prompt", prompt_length=len(user_prompt))

        # Handle continuation (approval submission) vs new turn
        if is_continuation and isinstance(request, ContinueRunRequest):
            return await self._continue_with_approvals(session_id, request)

        run_id = uuid.uuid4()
        prompt_run_id = (
            await self._prompt_origin_run_id(
                session_id,
                prompt_message_id,
                run_id,
                is_first_prompt=is_first_prompt,
            )
            if prompt_message_id is not None
            else None
        )
        await self._start_new_turn(
            agent_session,
            user_prompt=user_prompt,
            request_instructions=request_instructions,
            page_context=page_context,
            is_first_prompt=is_first_prompt,
            run_id=run_id,
            origin=origin,
            author_id=author_id,
            prompt_run_id=prompt_run_id,
            # Per-turn stream id: use the HTTP-minted id when provided, else mint
            # one. Pinned into the workflow input so the worker producer writes to
            # the same per-turn Redis key the reader joins (immune to the
            # stale-turn overwrite race).
            stream_id=active_stream_id or uuid.uuid4(),
        )

        # Return ChatResponse with session_id for streaming. Surface run_id so the
        # HTTP layer builds the stable bubble id from the value we just minted
        # rather than re-reading curr_run_id, which finalize_turn may clear before
        # the post-run refresh on a fast turn.
        stream_url = f"/api/agent/sessions/{session_id}/stream"
        return ChatResponse(
            stream_url=stream_url, chat_id=session_id, curr_run_id=run_id
        )

    async def _start_new_turn(
        self,
        agent_session: AgentSession,
        *,
        user_prompt: str | None,
        request_instructions: str | None,
        page_context: ChatPageContext | None,
        is_first_prompt: bool | None,
        run_id: uuid.UUID,
        stream_id: uuid.UUID,
        origin: UserMessageOrigin,
        author_id: uuid.UUID | None = None,
        prompt_run_id: uuid.UUID | None = None,
        trigger_id: uuid.UUID | None = None,
        trigger_chain: Sequence[uuid.UUID] = (),
        from_session_id: uuid.UUID | None = None,
        hop_count: int | None = None,
        steer_request_id: str | None = None,
    ) -> None:
        """Build the turn's config and start it as ``run_id`` on a validated session.

        ``prompt_run_id``: the run that first sent a retried prompt.
        ``trigger_id``: the trigger that sent the prompt, if any.
        ``trigger_chain``: the triggers that led to this turn, empty for chat.
        ``from_session_id`` and ``hop_count``: the peer agent session that sent
        the prompt and its hop count; None for a person's prompt.
        """
        session_id = agent_session.id
        # Titling eligibility must be decided before the workflow spawns: the
        # executor streams history rows mid-turn, so checking afterwards would
        # race. Placeholder titles ("Chat 1", "Slack thread", ...) vary by
        # surface, so first-prompt history is the signal, not the title text.
        if is_first_prompt is None:
            is_first_prompt = await self.is_first_prompt_for_session(session_id)
        should_auto_title = user_prompt is not None and is_first_prompt
        # Snapshot here so the detached task cannot overwrite a mid-flight rename.
        expected_title = agent_session.title

        # Build agent config and spawn workflow for new turn
        page_context_prompt = await self._page_context_prompt(
            agent_session, page_context
        )
        mention_prompt = await artifact_mention_prompt(self.role, agent_session)
        async with self._build_agent_config(agent_session) as agent_config:
            if request_instructions or page_context_prompt or mention_prompt:
                agent_config = replace(
                    agent_config,
                    instructions="\n\n".join(
                        part
                        for part in (
                            agent_config.instructions,
                            request_instructions,
                            page_context_prompt,
                            mention_prompt,
                        )
                        if part
                    ),
                )
            backend = get_agent_backend(
                agent_session.backend_id, harness_type=agent_session.harness_type
            )
            await backend.start_turn(
                SessionTurnContext(
                    db=self.session,
                    session=agent_session,
                    role=self.execution_role,
                    config=agent_config,
                    prompt=user_prompt or "",
                    run_id=run_id,
                    stream_id=stream_id,
                    origin=origin,
                    author_id=author_id,
                    prompt_run_id=prompt_run_id,
                    trigger_id=trigger_id,
                    trigger_chain=tuple(trigger_chain),
                    from_session_id=from_session_id,
                    hop_count=hop_count,
                    steer_request_id=steer_request_id,
                )
            )

            # Spawn after the workflow starts so a rejected/failed turn never
            # renames the session.
            if should_auto_title and user_prompt is not None:
                task = asyncio.create_task(
                    _auto_title_session(
                        session_id=session_id,
                        user_prompt=_display_text(user_prompt, origin=origin),
                        expected_title=expected_title,
                        role=self.role,
                    )
                )
                _background_tasks.add(task)
                task.add_done_callback(
                    partial(_finalize_auto_title_task, session_id=session_id)
                )

    async def _prompt_origin_run_id(
        self,
        session_id: uuid.UUID,
        message_id: str,
        run_id: uuid.UUID,
        *,
        is_first_prompt: bool | None = None,
    ) -> uuid.UUID | None:
        """The run that first sent web message ``message_id``; None when ``run_id`` is it.

        Retry resends a client id before a reload and a history row id after one.
        """
        try:
            row_id = uuid.UUID(message_id)
        except ValueError:
            row_id = None
        row_run_id = None
        # History stamps only a user role's prompts; others never relay a prompt.
        # A session with no history yet cannot have a persisted prompt row.
        author_id = self.role.user_id if self.role.type == "user" else None
        if row_id is not None and author_id is not None and is_first_prompt is not True:
            row_run_id = await self.session.scalar(
                select(AgentSessionHistory.curr_run_id).where(
                    AgentSessionHistory.id == row_id,
                    AgentSessionHistory.session_id == session_id,
                    AgentSessionHistory.workspace_id == self.workspace_id,
                    # Only the sender's own prompt: another row's id must not hide a post.
                    AgentSessionHistory.author_id == author_id,
                )
            )
        return await resolve_prompt_origin(
            session_id, message_id, run_id, row_run_id=row_run_id
        )

    async def get_turn_lifecycle(
        self, agent_session: AgentSession
    ) -> TurnLifecycleResult:
        """Resolve live execution state through the session's backend."""
        curr_run_id = agent_session.curr_run_id
        if curr_run_id is None:
            return TurnLifecycleResult(TurnLifecycle.NONE, None)
        backend = find_agent_backend(agent_session.backend_id)
        if backend is None:
            return TurnLifecycleResult(TurnLifecycle.UNAVAILABLE, curr_run_id)
        lifecycle = await backend.get_turn_lifecycle(curr_run_id)
        return TurnLifecycleResult(lifecycle, curr_run_id)

    async def _is_attachable_continuation(self, agent_session: AgentSession) -> bool:
        """Probe whether the active stream is an open approval continuation.

        Approval-paused runs are still RUNNING in Temporal. A freshly rotated
        continuation is the exception: its marker is written before the stream ID
        is committed, so reconnects can safely wait on it while the run takes the
        decisions.
        """
        if agent_session.active_stream_id is None:
            return False
        try:
            stream = await AgentStream.new(
                session_id=agent_session.id,
                workspace_id=self.workspace_id,
                stream_id=agent_session.active_stream_id,
            )
            # Past this, a marker-only stream means the click never reached the
            # run; its cards are still pending, so the user can click again.
            return await stream.is_open_approval_continuation(
                unanswered_after=_UNANSWERED_CONTINUATION_SECONDS
            )
        except Exception as exc:
            logger.warning(
                "Failed to inspect approval continuation stream",
                session_id=str(agent_session.id),
                stream_id=str(agent_session.active_stream_id),
                error=str(exc),
            )
            return False

    async def get_stream_resume_state(
        self, agent_session: AgentSession
    ) -> StreamResumeState:
        """Resolve whether the session has a live stream a client can attach to."""
        lifecycle, curr_run_id = await self.get_turn_lifecycle(agent_session)
        has_live_stream = lifecycle is TurnLifecycle.RUNNING
        if has_live_stream and await self.has_pending_approvals(agent_session.id):
            has_live_stream = await self._is_attachable_continuation(agent_session)

        return StreamResumeState(
            lifecycle=lifecycle,
            curr_run_id=curr_run_id,
            active_stream_id=agent_session.active_stream_id,
            has_live_stream=has_live_stream,
        )

    async def validate_turn_request(
        self,
        session_id: uuid.UUID,
        request: ChatRequest | ContinueRunRequest | BasicChatRequest,
        *,
        resume_prepared_turn: bool = False,
    ) -> AgentSession:
        """Assert a turn can start before mutating session or stream state.

        Args:
            session_id: The ID of the session.
            request: The new message or approval continuation.
            resume_prepared_turn: Whether the caller may adopt a run that a
                caller-owned preparation already committed (``prepare_new_turn``
                retried after its commit). That run was admitted while
                entitled, so it skips the entitlement check like any turn
                already in flight. A direct dispatch's run is never adopted
                this way.
        """
        agent_session = await self.get_session(session_id)
        if not agent_session:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        _require_parent_session(agent_session)
        get_agent_backend(
            agent_session.backend_id, harness_type=agent_session.harness_type
        )
        match request:
            case ContinueRunRequest():
                # Approval decisions finish a turn that started while entitled,
                # so they skip the entitlement check. Refusing them would leave
                # the turn parked until someone cancels it.
                if agent_session.curr_run_id is None:
                    raise TracecatNotFoundError(
                        f"No active workflow run for session {session_id}"
                    )
                return agent_session
            case VercelChatRequest() | BasicChatRequest():
                await self._admit_message(
                    agent_session, resume_prepared_turn=resume_prepared_turn
                )
                await self._require_genuine_channel_message(agent_session, request)
                return agent_session
            case _:
                raise ValueError(f"Unsupported request type: {type(request)}")

    async def _require_genuine_channel_message(
        self,
        agent_session: AgentSession,
        request: VercelChatRequest | BasicChatRequest,
    ) -> None:
        """Refuse a written envelope, or a Retry of one the session never received."""
        if isinstance(request, BasicChatRequest):
            refuse_channel_envelope(request.message)
            return
        retried = _retried_channel_message(request.message)
        if retried is None:
            prompt = _extract_vercel_user_prompt(request.message)
            refuse_channel_envelope(prompt or "")
        elif await self._received_channel_message(agent_session, retried) is None:
            raise TracecatValidationError(
                "Only a channel message this session received can be retried"
            )

    async def _admit_message(
        self, agent_session: AgentSession, *, resume_prepared_turn: bool = False
    ) -> None:
        """Assert a new message may start a turn on this session."""
        admission = await self._read_message_admission(
            agent_session, resume_prepared_turn=resume_prepared_turn
        )
        admission.raise_if_refused()

    async def _read_message_admission(
        self, agent_session: AgentSession, *, resume_prepared_turn: bool = False
    ) -> MessageAdmission:
        """Read whether the session takes a new message, without refusing it."""
        entity_type = AgentSessionEntity(agent_session.entity_type)
        # Batch pending-approval and first-prompt checks in one round trip on
        # real service instances; honor direct overrides/patches in unit tests.
        if (
            "has_pending_approvals" not in self.__dict__
            and type(self).has_pending_approvals
            is AgentSessionService.has_pending_approvals
        ):
            has_pending, is_first = await self._read_admission_flags(agent_session.id)
            self._first_prompt_cache[agent_session.id] = is_first
        else:
            has_pending = await self.has_pending_approvals(agent_session.id)
        if has_pending:
            return MessageAdmission(
                awaiting_approvals=True,
                missing_entitlement=None,
                entity_type=entity_type,
            )
        # Only a caller-owned preparation clears the reservation
        # marker; a direct dispatch keeps it until the turn ends.
        # Refusing an adopted preparation would strand its committed
        # pointers: no workflow ever starts, so recovery cannot
        # release them.
        adopts_prepared_turn = (
            resume_prepared_turn
            and agent_session.curr_run_id is not None
            and agent_session.reserved_run_id is None
        )
        missing_entitlement = (
            None
            if adopts_prepared_turn
            else await missing_backend_entitlement(
                self.session,
                self.organization_id,
                agent_session.backend_id,
                entity_type=entity_type,
            )
        )
        return MessageAdmission(
            awaiting_approvals=False,
            missing_entitlement=missing_entitlement,
            entity_type=entity_type,
        )

    @staticmethod
    def _continuation_decisions(
        request: ContinueRunRequest,
    ) -> dict[str, SubmittedDecision]:
        """Map a web continuation onto submitted decisions.

        Raises:
            ApprovalDecisionInvalidError: On duplicate tool call IDs.
        """
        submitted_ids = [decision.tool_call_id for decision in request.decisions]
        if len(submitted_ids) != len(set(submitted_ids)):
            raise ApprovalDecisionInvalidError(
                "Approval decisions contain duplicate tool call IDs"
            )

        return {
            decision.tool_call_id: submitted_decision(decision, source=request.source)
            for decision in request.decisions
        }

    async def _continue_with_approvals(
        self,
        session_id: uuid.UUID,
        request: ContinueRunRequest,
    ) -> ChatResponse | None:
        """Submit web approval decisions to the waiting run, then record them.

        Returns None when every decision is already recorded, so the run has
        them. A retry of decisions whose outcome was unknown resubmits them
        under the same update id and returns their stream.

        Raises:
            TracecatNotFoundError: If no active session exists.
            TracecatConflictError: If a decision contradicts a recorded one, or
                the run refused it.
            ValueError: If the decisions do not match the session's approvals.
        """
        submission = await ApprovalSubmissionService(
            self.session, role=self.role
        ).submit_and_record(
            session_id=session_id,
            expected_batch_id=None,
            decisions=self._continuation_decisions(request),
            approved_by=await self._existing_user_id(self.role.user_id),
        )
        if isinstance(submission, ApprovalAlreadyApplied):
            logger.info(
                "Ignoring approval continuation the run already has",
                session_id=str(session_id),
                run_id=str(submission.run_id),
                source=request.source,
            )
            return None
        return ChatResponse(
            stream_url=f"/api/agent/sessions/{session_id}/stream",
            chat_id=session_id,
            active_stream_id=submission.stream_id,
            curr_run_id=submission.run_id,
        )

    async def decide(
        self,
        session_id: uuid.UUID,
        *,
        batch_id: uuid.UUID,
        decision: ApprovalDecision,
        source: str,
        approved_by: uuid.UUID | None = None,
    ) -> DecisionResult:
        """Submit one approval click to the waiting run, then record it.

        ``batch_id`` is the paused run's ``approval_batch_id``, so a click from
        an earlier pause does not match. ``source`` names the surface clicked.
        A stale or contradicting click is a result, not an error, so the caller
        can tell its user why.

        Raises:
            AgentControlUncertain: If the submission's fate is unknown; retrying the click is
                safe.
        """
        try:
            submission = await ApprovalSubmissionService(
                self.session, role=self.role
            ).submit_and_record(
                session_id=session_id,
                expected_batch_id=batch_id,
                decisions={
                    decision.tool_call_id: submitted_decision(decision, source=source)
                },
                approved_by=await self._existing_user_id(approved_by),
            )
        except (TracecatNotFoundError, ApprovalNoLongerActiveError):
            return DecisionRejected(
                reason="no_longer_active", tool_call_id=decision.tool_call_id
            )
        except ApprovalDecisionInvalidError:
            return DecisionRejected(
                reason="not_valid", tool_call_id=decision.tool_call_id
            )
        except ApproverNotAllowedError:
            return DecisionRejected(
                reason="not_allowed", tool_call_id=decision.tool_call_id
            )
        return DecisionRecorded(
            pending_tool_call_ids=submission.pending_tool_call_ids,
            resumed=RunRef(run_id=submission.run_id, stream_id=submission.stream_id)
            if isinstance(submission, ApprovalDelivered) and submission.resumed
            else None,
        )

    async def send_message(
        self,
        session_id: uuid.UUID,
        *,
        text: str,
        request_id: str,
        instructions: str | None = None,
        author_id: uuid.UUID | None = None,
    ) -> MessageResult:
        """Start a run for the message, or steer or refuse it while one is going.

        ``instructions`` is model-only context for a new turn; a steer into a
        running turn carries only ``text``. ``author_id`` is the linked Tracecat
        user who sent it, recorded as the message's author either way. When the run that refused the start
        finishes before the steer, the message is reported busy for that run.
        A steered message retried once the session is free starts a new turn:
        its own run never started, so the retry reads as a new message.

        It raises whatever ``start_message`` and ``steer_message`` raise, except
        their refusals that another run holds or none is running.
        """
        try:
            return await self.start_message(
                session_id,
                text=text,
                request_id=request_id,
                instructions=instructions,
                author_id=author_id,
            )
        except SessionTurnActiveError as e:
            holder = e.run_id
        steered = await self._steer_running_turn(
            session_id, text=text, request_id=request_id, author_id=author_id
        )
        if isinstance(steered, TurnLifecycle):
            return RunBusy(run_id=holder)
        return steered

    async def start_message(
        self,
        session_id: uuid.UUID,
        *,
        text: str,
        request_id: str,
        instructions: str | None = None,
        page_context: ChatPageContext | None = None,
        author_id: uuid.UUID | None = None,
        origin: UserMessageOrigin = UserMessageOrigin.CHANNEL,
        trigger_id: uuid.UUID | None = None,
        trigger_chain: Sequence[uuid.UUID] = (),
        from_session_id: uuid.UUID | None = None,
        hop_count: int | None = None,
        steer_request_id: str | None = None,
    ) -> RunStarted:
        """Start a turn for the message, recording ``author_id`` as its author.

        ``origin`` is where the message entered: channel ingress by default, or
        ``TRACECAT`` for a caller inside Tracecat, such as a trigger.
        ``trigger_id`` is that trigger, set on the turn as ``TracecatTriggerId``.
        ``trigger_chain`` is the trigger chain that led to this turn; empty for
        interactive chat and channel messages.
        ``from_session_id`` and ``hop_count`` attribute a peer agent's message.

        A retry of the same ``request_id`` returns the run the first attempt
        started and re-issues a start whose outcome was lost. Recovery may
        tombstone that lost start; the retry then starts the next attempt's run.

        Raises:
            SessionTurnActiveError: If another run holds the session; nothing
                was started.
            TracecatValidationError: If ``request_id`` is blank.
            TracecatNotFoundError: If no session exists with this ID.
            SessionAwaitingApprovalsError: If the session waits for approvals.
            EntitlementRequired: If the session's backend is no longer entitled.
            SessionDispatchUncertain: If the start's outcome is unknown; retrying
                the message is safe.
            TracecatConflictError: If every attempt's start was lost, or the
                start kept racing a concurrent one.
        """
        agent_session, backend, admission = await self._load_message_session(
            session_id, request_id
        )
        for attempt in range(_MESSAGE_ADMISSION_TRIES):
            # Looked up before any refusal: an accepted retry is never refused.
            run = await self._message_run(backend, session_id, request_id)
            if isinstance(run, RunStarted):
                return run
            admission.raise_if_refused()
            run_id = run
            if attempt == 0:
                # Spares building the config when the lock would refuse anyway. Our
                # own reservation's ID was just read as missing, so it is not running.
                curr_run_id = agent_session.curr_run_id
                if curr_run_id is not None and curr_run_id != run_id:
                    lifecycle, _ = await self.get_turn_lifecycle(agent_session)
                    if lifecycle is TurnLifecycle.RUNNING:
                        raise SessionTurnActiveError(curr_run_id)
            try:
                await self._start_new_turn(
                    agent_session,
                    user_prompt=text,
                    request_instructions=instructions,
                    page_context=page_context,
                    is_first_prompt=None,
                    run_id=run_id,
                    origin=origin,
                    author_id=author_id,
                    stream_id=uuid.uuid4(),
                    trigger_id=trigger_id,
                    trigger_chain=trigger_chain,
                    from_session_id=from_session_id,
                    hop_count=hop_count,
                    steer_request_id=steer_request_id,
                )
                return RunStarted(run_id=run_id)
            except TurnAlreadyStarted:
                continue  # Re-read who holds the ID.
        raise TracecatConflictError(
            f"Could not start message {request_id} in session {session_id}: "
            "it kept racing a concurrent start"
        )

    @contextlib.asynccontextmanager
    async def queued_turn_context(
        self,
        session_id: uuid.UUID,
        *,
        run_as_user_id: UserID,
        run_id: uuid.UUID,
        prompt: str,
        origin: UserMessageOrigin,
        author_id: uuid.UUID | None,
        from_session_id: uuid.UUID | None,
        hop_count: int | None,
    ) -> AsyncIterator[SessionWorkflowContext]:
        """The workflow context of a queued message's turn, resolved as it starts.

        The turn acts as ``run_as_user_id``, with their scopes and access as
        they are now rather than when the message was queued, and with the
        session's agent config built for them. It passes the gates a new
        message's turn passes, apart from those the running turn already holds.
        ``run_id`` is also its stream ID.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatAuthorizationError: If the turn may not start: it names an
                author other than the person, a preset builder's person lacks
                ``agent:update``, the person or organization is inactive, the person no longer holds
                ``agent:execute`` here or may no longer act on the session, the
                session is a subagent's, or the organization lost an entitlement
                the session needs.
        """
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Agent session {session_id} not found")
        organization_id = self.role.organization_id
        if organization_id is None:
            raise TracecatAuthorizationError("A queued turn needs an organization")
        if author_id is not None and author_id != run_as_user_id:
            # Authorship grants participation in the session.
            raise TracecatAuthorizationError(
                "A queued message's author can only be the person it runs as"
            )
        if agent_session.spawned_by_session_id is not None:
            # Only the parent's runtime executes a spawned child.
            raise TracecatAuthorizationError(
                f"Session {session_id} is a subagent's; a queued turn can't start there"
            )
        user = await self.session.get(User, run_as_user_id)
        organization_active = await self.session.scalar(
            select(Organization.is_active).where(Organization.id == organization_id)
        )
        active = user is not None and user.is_active and bool(organization_active)
        if not active:
            raise TracecatAuthorizationError(
                "The person this message runs as, or their organization, is inactive"
            )
        if await missing_backend_entitlement(
            self.session,
            organization_id,
            agent_session.backend_id,
            entity_type=AgentSessionEntity(agent_session.entity_type),
        ):
            raise TracecatAuthorizationError(
                f"The organization is no longer entitled to session {session_id}'s agent backend"
            )
        # Live, not cached: a role changed since the message was queued applies.
        scopes = await query_effective_scopes(
            self.session,
            run_as_user_id,
            organization_id,
            self.workspace_id,
        )
        acting = AgentSessionService(
            self.session,
            role=Role(
                type="user",
                user_id=run_as_user_id,
                workspace_id=self.workspace_id,
                organization_id=organization_id,
                service_id=self.role.service_id,
                scopes=scopes,
            ),
        )
        if (
            not has_scope(scopes, "agent:execute")
            or not (await acting.session_access(agent_session)).act
        ):
            raise TracecatAuthorizationError(
                f"The person this message runs as can no longer act on session {session_id}"
            )
        if agent_session.id in await acting.get_workspace_chat_session_ids(
            [agent_session.id]
        ) and not await is_workspace_chat_entitled(self.session, acting.role):
            raise TracecatAuthorizationError(
                f"Session {session_id} needs Workspace Chat, which isn't available"
            )
        if agent_session.entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER and (
            not has_scope(scopes, "agent:update")
        ):
            # A builder turn edits its preset, as the chat API requires.
            raise TracecatAuthorizationError(
                f"Session {session_id} edits an agent, which needs agent:update"
            )
        mention_prompt = await artifact_mention_prompt(acting.role, agent_session)
        async with acting._build_agent_config(agent_session) as config:
            if mention_prompt:
                config = replace(
                    config,
                    instructions="\n\n".join(
                        part for part in (config.instructions, mention_prompt) if part
                    ),
                )
            yield workflow_context(
                SessionTurnContext(
                    db=self.session,
                    session=agent_session,
                    role=acting.execution_role,
                    config=config,
                    prompt=prompt,
                    run_id=run_id,
                    stream_id=run_id,
                    origin=origin,
                    author_id=author_id,
                    from_session_id=from_session_id,
                    hop_count=hop_count,
                )
            )

    async def steer_message(
        self,
        session_id: uuid.UUID,
        *,
        text: str,
        request_id: str,
        author_id: uuid.UUID | None = None,
    ) -> MessageResult:
        """Steer the session's running turn with the message, or report it busy.

        Unlike the web control ``steer``, it is keyed by ``request_id`` and a
        refusal is ``RunBusy``. A message whose own run already started returns
        that run as accepted and steers nothing. The message's run id is the
        steer id, so a retry never reaches a second turn.

        Raises:
            TracecatValidationError: If ``request_id`` is blank.
            TracecatNotFoundError: If no session exists with this ID.
            SessionAwaitingApprovalsError: If the session waits for approvals.
            EntitlementRequired: If the session's backend is no longer entitled.
            SessionDispatchUncertain: If the message's run state is unknown;
                retrying the message is safe.
            AgentControlUncertain: If the steer's outcome is unknown; retrying
                the message is safe.
            TracecatConflictError: If the session has no running turn, or every
                attempt's start of the message was lost.
        """
        steered = await self._steer_running_turn(
            session_id, text=text, request_id=request_id, author_id=author_id
        )
        if isinstance(steered, TurnLifecycle):
            raise TracecatConflictError(
                "Agent session does not have an active turn",
                detail={"lifecycle": steered.value},
            )
        return steered

    async def _steer_running_turn(
        self,
        session_id: uuid.UUID,
        *,
        text: str,
        request_id: str,
        author_id: uuid.UUID | None,
    ) -> MessageResult | TurnLifecycle:
        """Steer the session's running turn, or return the lifecycle seen if none."""
        agent_session, backend, admission = await self._load_message_session(
            session_id, request_id
        )
        # Re-read even after a start saw another run: this message's own run may
        # have started and finished since, and must not be delivered twice.
        message_run = await self._message_run(backend, session_id, request_id)
        if isinstance(message_run, RunStarted):
            return message_run
        admission.raise_if_refused()
        # The loaded row may name a run that has since released the session.
        await self._reload_current_run(agent_session)
        # A duplicate delivery may have reserved this message's run since the lookup.
        # The row proves only the reservation; never steer into it.
        if agent_session.curr_run_id == message_run:
            if await backend.turn_start_state(message_run) == "started":
                return RunStarted(run_id=message_run)
            raise SessionDispatchUncertain(
                "This message's run is reserved but its start is unconfirmed"
            )
        lifecycle, curr_run_id = await self.get_turn_lifecycle(agent_session)
        if lifecycle is not TurnLifecycle.RUNNING or curr_run_id is None:
            return lifecycle
        if not backend.steering:
            return RunBusy(run_id=curr_run_id)
        try:
            # The message's run id doubles as its steer id, deduplicated per session.
            steered = await backend.steer(
                curr_run_id,
                message_run,
                text,
                # A channel message never falls back to the role: its sender may be unlinked.
                author_id=author_id,
                origin=UserMessageOrigin.CHANNEL,
            )
        except AgentControlRejected:
            steered = False
        return (
            RunSteered(run_id=curr_run_id) if steered else RunBusy(run_id=curr_run_id)
        )

    async def list_peer_sessions(
        self, session_id: uuid.UUID, *, sender_user_id: UserID | None
    ) -> list[PeerInfo]:
        """The peers a session may message: the other sessions in its group that
        the person running its turn may act on.

        Raises:
            PeerAccessError: If the session is in no group, no person runs its
                turn, or that person no longer holds ``agent:execute`` here.
        """
        roster = AgentPeerRosterService(self.session, self.role)
        peers = await roster.list_peers(session_id)
        acting = await self._peer_sender_service(sender_user_id)
        peer_sessions = await self.session.scalars(
            select(AgentSession).where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.id.in_([peer.session_id for peer in peers]),
            )
        )
        access = await acting.sessions_access(peer_sessions.all())
        return [
            peer
            for peer in peers
            if (peer_access := access.get(peer.session_id)) is not None
            and peer_access.act
        ]

    async def deliver_peer_message(
        self,
        *,
        from_session_id: uuid.UUID,
        to_session_id: uuid.UUID,
        text: str,
        interrupt: bool = False,
        sender_user_id: UserID | None,
    ) -> PeerDeliveryResult:
        """Deliver one agent session's message to a peer in its group; never waits.

        Both sessions must be in the same peer group, and the group's hop and
        turn budgets must allow the message. The message acts as
        ``sender_user_id``, the person running the sending turn as its signed
        token says: they must hold ``agent:execute`` and be able to act on the
        peer's session, as the chat API requires, and the peer's turn runs with
        their access. It has no person author: authorship would grant them
        participation in the peer's session.

        An idle peer starts a turn with it. A busy peer gets it queued behind
        its running turn, or steered into that turn when ``interrupt`` is set;
        a queue that refuses it because the turn is settling sends it as a new
        turn instead. A queued message's turn runs as the sender, its role and
        config resolved when it starts, so any busy peer can queue it. A steered
        message runs on the running turn's identity, so the message steers only
        a turn that can only be the sender's, and is queued otherwise. An outcome
        that is lost is reported as ``UNCERTAIN`` rather than raised, so the
        sender does not send it again. Replies come back the same way, as new
        messages to the sender.

        Raises:
            TracecatValidationError: If the sender messages itself, or the text
                is a ``/compact`` command or a channel message.
            PeerAccessError: If both sessions are not in the same group, checked
                again before every start, queue and steer; if no person runs the
                sending turn; or if they may not message the peer's session.
            PeerBudgetExceededError: If the hop or turn budget is spent.
            PeerBusyError: If the peer is busy and can neither queue nor steer,
                or stayed busy with a turn the message can't join.
            SessionAwaitingApprovalsError: If the peer waits for approvals.
        """
        refuse_peer_text(text)
        roster = AgentPeerRosterService(self.session, self.role)
        await roster.shared_group(
            from_session_id=from_session_id, to_session_id=to_session_id
        )
        # Act as the person running the sending turn, so the peer's turn gets
        # that person's tools and access, never more.
        acting = await self._peer_sender_service(sender_user_id)
        await acting._require_actable_session(to_session_id)
        ticket = await roster.admit(
            from_session_id=from_session_id, to_session_id=to_session_id
        )
        try:
            body = _peer_message_text(from_session_id, text)
            # Scope checks read the context role: make it the sender's, not the
            # gateway's, for the whole dispatch and the tasks it spawns.
            role_token = ctx_role.set(acting.role)
            try:
                delivery, run_id = await acting._dispatch_peer_message(
                    to_session_id,
                    ticket=ticket,
                    from_session_id=from_session_id,
                    body=body,
                    interrupt=interrupt,
                )
            finally:
                ctx_role.reset(role_token)
        except (SessionDispatchUncertain, AgentControlUncertain):
            # The peer may have the message: keep its ledger entry, and say so
            # instead of failing, so the sender doesn't send it again under a
            # new ID.
            return PeerDeliveryResult(
                message_id=ticket.message_id,
                delivery=PeerDelivery.UNCERTAIN,
                run_id=None,
                hop_count=ticket.hop_count,
            )
        except Exception:
            await self.session.rollback()
            await roster.withdraw(ticket.message_id)
            raise
        return PeerDeliveryResult(
            message_id=ticket.message_id,
            delivery=delivery,
            run_id=run_id,
            hop_count=ticket.hop_count,
        )

    async def _dispatch_peer_message(
        self,
        session_id: uuid.UUID,
        *,
        ticket: PeerTicket,
        from_session_id: uuid.UUID,
        body: str,
        interrupt: bool,
    ) -> tuple[PeerDelivery, uuid.UUID]:
        """Start a turn with the message, or queue or steer it into the running one."""
        # The ledger entry's ID keys every attempt, so a retry never delivers twice.
        request_id = str(ticket.message_id)
        # How to join a busy peer, picked once, so one ID never both steers and queues.
        join: _PeerJoin | None = None
        for attempt in range(_MESSAGE_ADMISSION_TRIES):
            if attempt:
                # A refused queue means the running turn is settling; let it finish.
                await asyncio.sleep(_PEER_SETTLE_BACKOFF_SECONDS * attempt)
            await self._require_peers(from_session_id, session_id)
            try:
                started = await self.start_message(
                    session_id,
                    text=body,
                    request_id=request_id,
                    # A peer's message has no person author: authorship grants
                    # participation, and the runtime refuses both set at once.
                    author_id=None,
                    origin=UserMessageOrigin.TRACECAT,
                    from_session_id=from_session_id,
                    hop_count=ticket.hop_count,
                )
                return PeerDelivery.STARTED, started.run_id
            except SessionTurnActiveError:
                pass
            delivered, join = await self._peer_into_running_turn(
                session_id,
                request_id=request_id,
                from_session_id=from_session_id,
                hop_count=ticket.hop_count,
                body=body,
                interrupt=interrupt,
                join=join,
            )
            if delivered is not None:
                return delivered
        raise PeerBusyError(
            f"Session {session_id} stayed busy; send the message again later"
        )

    async def _peer_into_running_turn(
        self,
        session_id: uuid.UUID,
        *,
        request_id: str,
        from_session_id: uuid.UUID,
        hop_count: int,
        body: str,
        interrupt: bool,
        join: _PeerJoin | None,
    ) -> tuple[tuple[PeerDelivery, uuid.UUID] | None, _PeerJoin | None]:
        """Queue or steer the message into the running turn.

        Returns the delivery, or None to start a turn instead, and how this
        delivery joins a busy peer, once picked.
        """
        agent_session, backend, admission = await self._load_message_session(
            session_id, request_id
        )
        # This message's own turn may have started since the refused start.
        message_run = await self._message_run(backend, session_id, request_id)
        if isinstance(message_run, RunStarted):
            return (PeerDelivery.STARTED, message_run.run_id), join
        admission.raise_if_refused()
        await self._reload_current_run(agent_session)
        if agent_session.curr_run_id == message_run:
            if await backend.turn_start_state(message_run) == "started":
                return (PeerDelivery.STARTED, message_run), join
            raise SessionDispatchUncertain(
                "This message's run is reserved but its start is unconfirmed"
            )
        lifecycle, curr_run_id = await self.get_turn_lifecycle(agent_session)
        if lifecycle is not TurnLifecycle.RUNNING or curr_run_id is None:
            return None, join
        if join is None:
            join = await self._peer_join(agent_session, backend, interrupt=interrupt)
        if join == "wait":
            return None, join

        steer = join == "steer"
        await self._require_peers(from_session_id, session_id)
        try:
            if steer:
                # The message's run id doubles as its steer id, deduplicated per session.
                accepted = await backend.steer(
                    curr_run_id,
                    message_run,
                    body,
                    # A peer's message has no person author: authorship grants
                    # participation, and the runtime refuses both set at once.
                    author_id=None,
                    origin=UserMessageOrigin.TRACECAT,
                    from_session_id=from_session_id,
                    hop_count=hop_count,
                )
            else:
                # A queued message starts the next turn as this run id.
                accepted = await backend.enqueue(
                    curr_run_id,
                    message_run,
                    body,
                    # A peer's message has no person author: authorship grants
                    # participation, and the runtime refuses both set at once.
                    author_id=None,
                    origin=UserMessageOrigin.TRACECAT,
                    # The queued turn re-resolves the sender's role when it starts.
                    run_as_user_id=self.role.user_id,
                    from_session_id=from_session_id,
                    hop_count=hop_count,
                )
        except AgentControlRejected:
            accepted = False
        if not accepted:
            return None, join
        if steer:
            return (PeerDelivery.STEERED, curr_run_id), join
        return (PeerDelivery.QUEUED, message_run), join

    async def _peer_join(
        self,
        agent_session: AgentSession,
        backend: AgentBackend[Any, Any],
        *,
        interrupt: bool,
    ) -> _PeerJoin:
        """How a peer message joins a busy session: steer, queue, or wait for the turn.

        A queued message's turn re-resolves the sender's role when it starts, so
        queueing is safe for any peer. A steered message runs on the running
        turn's identity, so it steers only a turn that can only be the sender's;
        an interrupt into any other turn is queued instead.

        Raises:
            PeerBusyError: If the peer's agent runtime can neither queue nor steer.
        """
        if not backend.enqueuing and not backend.steering:
            raise PeerBusyError(
                "The peer is busy and its agent runtime cannot queue messages"
            )
        if (interrupt or not backend.enqueuing) and backend.steering:
            if await self._only_owner_runs_turns(agent_session):
                return "steer"
        return "queue" if backend.enqueuing else "wait"

    async def _peer_sender_service(
        self, sender_user_id: UserID | None
    ) -> AgentSessionService:
        """This service acting as the person running the sending turn."""
        return AgentSessionService(
            self.session, role=await self._peer_sender_role(sender_user_id)
        )

    async def _peer_sender_role(self, sender_user_id: UserID | None) -> Role:
        """The role a peer message acts as: the sending turn's person, in this workspace.

        Raises:
            PeerAccessError: If no person runs the sending turn, they or their
                organization are inactive, or they no longer hold
                ``agent:execute`` here.
        """
        if sender_user_id is None:
            raise PeerAccessError(
                "Only a turn a person runs can message peers; this one runs as a service"
            )
        if self.role.organization_id is None:
            raise PeerAccessError("Peer messages need an organization")
        # A suspension keeps role assignments, so scopes alone would still pass.
        user = await self.session.get(User, sender_user_id)
        organization_active = await self.session.scalar(
            select(Organization.is_active).where(
                Organization.id == self.role.organization_id
            )
        )
        if user is None or not user.is_active or not organization_active:
            raise PeerAccessError(
                "The person running this session, or their organization, is inactive"
            )
        # Live, not cached: a revoked role stops delivery at once.
        scopes = await query_effective_scopes(
            self.session,
            sender_user_id,
            self.role.organization_id,
            self.workspace_id,
        )
        if not has_scope(scopes, "agent:execute"):
            raise PeerAccessError(
                "The person running this session can no longer run agents in this workspace"
            )
        return Role(
            type="user",
            user_id=sender_user_id,
            workspace_id=self.workspace_id,
            organization_id=self.role.organization_id,
            service_id="tracecat-mcp",
            scopes=scopes,
        )

    async def _require_actable_session(self, session_id: uuid.UUID) -> None:
        """Refuse a session this role may not run a turn in, as the chat API would.

        The role must be able to act on it, a preset builder needs
        ``agent:update``, and a Workspace Chat session needs the entitlement.

        Raises:
            TracecatAuthorizationError: If any of these fails.
        """
        target = await self.get_session(session_id)
        if target is None or not (await self.session_access(target)).act:
            raise TracecatAuthorizationError(
                f"This person cannot act on session {session_id}"
            )
        if target.entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER and not (
            self.role.scopes is not None and has_scope(self.role.scopes, "agent:update")
        ):
            raise TracecatAuthorizationError(
                f"Session {session_id} edits an agent, which needs agent:update"
            )
        if target.id in await self.get_workspace_chat_session_ids(
            [target.id]
        ) and not await is_workspace_chat_entitled(self.session, self.role):
            raise TracecatAuthorizationError(
                f"Session {session_id} needs Workspace Chat, which isn't available"
            )

    async def _only_owner_runs_turns(self, agent_session: AgentSession) -> bool:
        """Whether every turn in the session runs as this role's user.

        True only for a session the user owns that nobody else can start a turn
        in: not a workflow's (shared with every agent runner), not linked to a
        channel thread, and with no message from another person.
        """
        if (
            agent_session.created_by is None
            or agent_session.created_by != self.role.user_id
            or agent_session.entity_type == AgentSessionEntity.WORKFLOW
        ):
            return False
        if await self.channel_linked_session_ids([agent_session.id]):
            return False
        other_author = await self.session.scalar(
            select(
                exists().where(
                    AgentSessionHistory.session_id == agent_session.id,
                    AgentSessionHistory.author_id.is_not(None),
                    AgentSessionHistory.author_id != agent_session.created_by,
                )
            )
        )
        await self.session.commit()
        return not other_author

    async def _require_peers(
        self, from_session_id: uuid.UUID, to_session_id: uuid.UUID
    ) -> None:
        """Re-check both sessions share a group and this role may still message the
        peer, then commit before any control call."""
        roster = AgentPeerRosterService(self.session, self.role)
        await roster.shared_group(
            from_session_id=from_session_id, to_session_id=to_session_id
        )
        await self._require_actable_session(to_session_id)
        await self.session.commit()

    async def _load_message_session(
        self, session_id: uuid.UUID, request_id: str
    ) -> tuple[AgentSession, AgentBackend[Any, Any], MessageAdmission]:
        """Load a message's session, its backend, and its admission.

        The caller refuses only after its run lookup, so an accepted retry is
        never refused. Commits, so Temporal is never awaited mid-transaction.
        """
        # Every blank ID would share one run and read as a retry.
        if not request_id.strip():
            raise TracecatValidationError("request_id must not be blank")
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        _require_parent_session(agent_session)
        backend = get_agent_backend(
            agent_session.backend_id, harness_type=agent_session.harness_type
        )
        admission = await self._read_message_admission(agent_session)
        await self.session.commit()
        return agent_session, backend, admission

    async def _reload_current_run(self, agent_session: AgentSession) -> None:
        """Re-read the session's current run, then commit to end the transaction."""
        await self.session.refresh(agent_session, ["curr_run_id"])
        await self.session.commit()

    @staticmethod
    async def _message_run(
        backend: AgentBackend[Any, Any],
        session_id: uuid.UUID,
        request_id: str,
    ) -> RunStarted | uuid.UUID:
        """The message's run if it already started, else the run id to start.

        A tombstoned run's start was lost and closed by recovery; the next
        attempt's run replaces it.

        Raises:
            SessionDispatchUncertain: If the run's state is unknown.
            TracecatConflictError: If every attempt is tombstoned.
        """
        for attempt in range(_MESSAGE_ADMISSION_TRIES):
            run_id = message_run_id(session_id, request_id, attempt)
            match await backend.turn_start_state(run_id):
                case "started":
                    return RunStarted(run_id=run_id)
                case "missing":
                    return run_id
                case "tombstoned":
                    continue
        raise TracecatConflictError(
            f"Could not admit message {request_id} to session {session_id}: "
            "every attempt's start was lost"
        )

    async def stop_run(self, session_id: uuid.UUID, *, run_id: uuid.UUID) -> StopResult:
        """Stop ``run_id`` if it is still the session's current run, never a newer one.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            AgentControlUncertain: If the cancel's outcome is unknown; retrying is
                safe.
        """
        agent_session = await self._controlled_session(session_id)
        curr_run_id = agent_session.curr_run_id
        if curr_run_id is not None and curr_run_id != run_id:
            return RunSuperseded(current_run_id=curr_run_id)
        lifecycle, cancelled_run_id = await self._cancel_if_running(agent_session)
        if lifecycle is not TurnLifecycle.RUNNING or cancelled_run_id is None:
            return RunAlreadyFinished(run_id=run_id)
        return RunStopping(run_id=cancelled_run_id)

    async def list_pending(self, session_id: uuid.UUID) -> AgentSessionPendingRead:
        """List the session's user messages the model has not read, in send order.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatConflictError: If the session's backend is unavailable or
                cannot list pending messages.
        """
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        try:
            backend = get_agent_backend(
                agent_session.backend_id, harness_type=agent_session.harness_type
            )
        except TracecatValidationError as e:
            raise TracecatConflictError(str(e)) from e
        if not backend.listing_pending:
            raise TracecatConflictError(
                "This agent backend does not support listing pending messages"
            )
        pending = await backend.list_pending(session_id)
        return AgentSessionPendingRead(
            session_id=session_id,
            items=[
                AgentPendingMessageRead(
                    id=message.id,
                    type=message.type,
                    text=_display_text(message.text, origin=message.origin),
                    created_at=message.created_at,
                )
                for message in pending
            ],
        )

    async def request_cancel(
        self,
        session_id: uuid.UUID,
        *,
        reason: Literal["user_cancel"] = "user_cancel",
    ) -> AgentSessionCancelResponse:
        """Request graceful cancellation for the active agent workflow turn.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatConflictError: If the session has no active (RUNNING) turn.
        """
        agent_session = await self._controlled_session(session_id)
        lifecycle, curr_run_id = await self._cancel_if_running(agent_session)
        if lifecycle is not TurnLifecycle.RUNNING or curr_run_id is None:
            raise TracecatConflictError(
                "Agent session does not have an active turn",
                detail={"lifecycle": lifecycle.value},
            )
        return AgentSessionCancelResponse(
            session_id=session_id,
            run_id=curr_run_id,
            reason=reason,
        )

    async def _controlled_session(self, session_id: uuid.UUID) -> AgentSession:
        """The session a control targets, once the caller may control it.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
        """
        agent_session = await self.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")

        if (
            AgentSessionEntity(agent_session.entity_type)
            is AgentSessionEntity.WORKSPACE_CHAT
        ):
            await self.require_entitlement(Entitlement.WORKSPACE_CHAT)
        return agent_session

    async def _cancel_if_running(
        self, agent_session: AgentSession
    ) -> TurnLifecycleResult:
        """Cancel the session's turn if it is running; return the lifecycle seen.

        Raises:
            AgentControlUncertain: If Temporal cannot say whether the turn runs.
        """
        curr_run_id = agent_session.curr_run_id
        backend = find_agent_backend(agent_session.backend_id)
        if curr_run_id is None or backend is None:
            return await self.get_turn_lifecycle(agent_session)
        lifecycle = await backend.get_turn_lifecycle_for_control(curr_run_id)
        if lifecycle is TurnLifecycle.RUNNING:
            await get_agent_backend(
                agent_session.backend_id, harness_type=agent_session.harness_type
            ).cancel(curr_run_id)
        return TurnLifecycleResult(lifecycle, curr_run_id)

    async def control(
        self, session_id: uuid.UUID, request: AgentControlRequest
    ) -> AgentControlReceipt:
        """Dispatch a control request to the session's running turn (or start one for steer).

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatValidationError: If a steer carries a forged channel envelope.
            SessionAwaitingApprovalsError: If a steer fallback tries to start a
                new turn while the session waits for approval decisions.
            SubagentSessionReadOnlyError: If a steer fallback tries to start a
                new turn on a spawned subagent session.
            EntitlementRequired: If the workspace lacks a required entitlement.
            TracecatConflictError: If ``withdraw`` or ``cancel`` finds no running
                turn, the backend is unavailable or lacks the control, or a steer
                kept racing concurrent turns.
            AgentControlRejected: If the turn refused the control outright.
            AgentControlUncertain: If the outcome is unknown or a closing turn
                still holds the session past the settle wait; retry with the same ID.
            SessionDispatchUncertain: If a fallback turn start's outcome is
                unknown; retry with the same ID.
        """
        match request:
            case AgentSteerControl():
                return await self.steer(session_id, request)
            case AgentWithdrawControl():
                return await self.withdraw(session_id, request)
            case AgentCancelControl():
                try:
                    cancelled = await self.request_cancel(session_id)
                except TracecatValidationError as e:
                    # Unavailable backends are conflicts here, as for steer and withdraw.
                    raise TracecatConflictError(str(e)) from e
                return AgentControlReceipt(
                    id=request.id,
                    type=request.type,
                    run_id=cancelled.run_id,
                    status="accepted",
                )

    @staticmethod
    def _steer_status_for_command_state(state: CommandState) -> AgentControlStatus:
        if state is CommandState.REJECTED:
            return "rejected"
        if state is CommandState.WITHDRAWN:
            return "withdrawn"
        return "accepted"

    async def _delivered_steer(
        self, session_id: uuid.UUID, request_id: str
    ) -> tuple[uuid.UUID, AgentControlStatus] | None:
        """Return the first turn and status of a steer already recorded by a backend."""
        delivered = await find_delivered_steer(
            self.session,
            session_id=session_id,
            workspace_id=self.workspace_id,
            request_id=request_id,
        )
        if delivered is None:
            return None
        return delivered.turn_id, self._steer_status_for_command_state(delivered.state)

    async def _start_steer_fallback(
        self,
        agent_session: AgentSession,
        *,
        backend: AgentBackend[Any, Any],
        request: AgentSteerControl,
        author_id: uuid.UUID | None,
        closing_run_id: uuid.UUID | None,
    ) -> tuple[AgentControlReceipt | None, uuid.UUID | None]:
        """Start a turn for a steer, waiting briefly if a closing turn is releasing.

        Returns ``(receipt, None)`` once a turn starts or an earlier delivery is
        observed, or ``(None, holder_run_id)`` if an active turn still holds the
        session.
        """
        session_id = agent_session.id
        request_id = str(request.id)
        max_tries = _MESSAGE_ADMISSION_TRIES if closing_run_id is not None else 1
        for settle_attempt in range(max_tries):
            if settle_attempt > 0:
                await asyncio.sleep(_STEER_SETTLE_BACKOFF_SECONDS * settle_attempt)
                delivered = await self._delivered_steer(session_id, request_id)
                if delivered is not None:
                    await self.session.commit()
                    delivered_run_id, delivered_status = delivered
                    return (
                        AgentControlReceipt(
                            id=request.id,
                            type=request.type,
                            run_id=delivered_run_id,
                            status=delivered_status,
                        ),
                        None,
                    )
                await self._reload_current_run(agent_session)
                message_run = await self._message_run(backend, session_id, request_id)
                if isinstance(message_run, RunStarted):
                    return (
                        AgentControlReceipt(
                            id=request.id,
                            type=request.type,
                            run_id=message_run.run_id,
                            status="started",
                        ),
                        None,
                    )
            try:
                started = await self.start_message(
                    session_id,
                    text=request.text,
                    request_id=request_id,
                    page_context=request.page_context,
                    author_id=author_id,
                    origin=UserMessageOrigin.TRACECAT,
                    steer_request_id=request_id,
                )
            except SteerAlreadyDeliveredError as e:
                return (
                    AgentControlReceipt(
                        id=request.id,
                        type=request.type,
                        run_id=e.turn_id,
                        status=self._steer_status_for_command_state(e.state),
                    ),
                    None,
                )
            except SessionTurnActiveError as e:
                if closing_run_id is not None and e.run_id == closing_run_id:
                    continue
                return None, e.run_id
            return (
                AgentControlReceipt(
                    id=request.id,
                    type=request.type,
                    run_id=started.run_id,
                    status="started",
                ),
                None,
            )
        return None, closing_run_id

    async def steer(
        self, session_id: uuid.UUID, request: AgentSteerControl
    ) -> AgentControlReceipt:
        """Deliver a steering message to the running turn, or start a turn if none runs.

        When the session has no running turn, or the running turn is closing and
        refuses the steer, starts a new turn keyed by ``request.id`` through
        ``start_message`` so retries return the first outcome and reach at most
        one turn. ``request.page_context`` applies only when a new turn starts
        and is ignored when steering a running turn.
        """
        refuse_channel_envelope(request.text)
        request_id = str(request.id)
        author_id = self.role.user_id if self.role.type == "user" else None

        agent_session, backend = await self._resolve_control_backend(
            session_id, "steer"
        )
        entity_type = AgentSessionEntity(agent_session.entity_type)

        for _ in range(_MESSAGE_ADMISSION_TRIES):
            # Checked before any refusal or fallback: a retry of a steer a turn
            # already admitted returns that first outcome and never starts a
            # second turn once that turn finishes.
            delivered = await self._delivered_steer(session_id, request_id)
            if delivered is not None:
                await self.session.commit()
                delivered_run_id, delivered_status = delivered
                return AgentControlReceipt(
                    id=request.id,
                    type=request.type,
                    run_id=delivered_run_id,
                    status=delivered_status,
                )
            # A steer is new user input whether it joins a running turn or
            # starts a new one, so it requires the backend entitlement.
            # Pending-approval and subagent checks apply only when starting a
            # new turn (inside `start_message`), so approval-paused and running
            # subagent turns stay steerable.
            missing_entitlement = await missing_backend_entitlement(
                self.session,
                self.organization_id,
                agent_session.backend_id,
                entity_type=entity_type,
            )
            # Refresh curr_run_id and close the DB transaction BEFORE querying
            # Temporal for our fallback run. Observing `observed_run_id` first
            # establishes a happens-before barrier: any fallback run that
            # finished before `observed_run_id` started is already visible in
            # `_message_run`, so this request can never steer a later turn
            # after its fallback already executed.
            await self._reload_current_run(agent_session)
            observed_run_id = agent_session.curr_run_id

            # Looked up after `observed_run_id` and before entitlement refusal:
            # a retry of a steer that already started its own turn returns that
            # run and never steers into it or any later turn.
            message_run = await self._message_run(backend, session_id, request_id)
            if isinstance(message_run, RunStarted):
                return AgentControlReceipt(
                    id=request.id,
                    type=request.type,
                    run_id=message_run.run_id,
                    status="started",
                )
            if missing_entitlement is not None:
                raise session_backend_not_entitled(
                    missing_entitlement, entity_type=entity_type
                )

            steered_run_id: uuid.UUID | None = None
            # Only ever steer the run observed before `_message_run`, never a
            # later turn and never this message's own reserved run.
            if observed_run_id is not None and observed_run_id != message_run:
                lifecycle = await backend.get_turn_lifecycle(observed_run_id)
                if lifecycle is TurnLifecycle.RUNNING:
                    steered_run_id = observed_run_id
                    try:
                        accepted = await backend.steer(
                            observed_run_id,
                            request.id,
                            request.text,
                            author_id=author_id,
                            origin=UserMessageOrigin.TRACECAT,
                        )
                    except AgentControlRejected:
                        accepted = False
                    if accepted:
                        return AgentControlReceipt(
                            id=request.id,
                            type=request.type,
                            run_id=observed_run_id,
                            status="accepted",
                        )
                    # If the backend recorded a command row (e.g. rejected or
                    # already admitted by an earlier turn), return that outcome
                    # immediately; otherwise the turn was cancelled/closing/full
                    # and we wait for it to release below.
                    delivered = await self._delivered_steer(session_id, request_id)
                    if delivered is not None:
                        await self.session.commit()
                        delivered_run_id, delivered_status = delivered
                        return AgentControlReceipt(
                            id=request.id,
                            type=request.type,
                            run_id=delivered_run_id,
                            status=delivered_status,
                        )
                    # Reload curr_run_id before start_message's pre-check so a
                    # turn that just released the session isn't read as stale.
                    await self._reload_current_run(agent_session)

            started, active_holder = await self._start_steer_fallback(
                agent_session,
                backend=backend,
                request=request,
                author_id=author_id,
                closing_run_id=steered_run_id,
            )
            if started is not None:
                return started
            if steered_run_id is not None and active_holder == steered_run_id:
                # The refusing turn still holds ownership past the settle wait.
                # Report uncertain (503) so the client retries safely with the
                # same request ID instead of losing the follow-up to a 409.
                raise AgentControlUncertain(
                    "Turn is still releasing the session; retry with the same ID"
                )
            # Another turn now holds the session (either started while idle
            # or replaced the closing turn); retry to steer it or return our
            # own run if a concurrent retry of this steer won.

        raise TracecatConflictError(
            f"Could not deliver steer {request.id} in session {session_id}: "
            "it kept racing concurrent turns"
        )

    async def withdraw(
        self, session_id: uuid.UUID, request: AgentWithdrawControl
    ) -> AgentControlReceipt:
        """Take back the user's pending messages that the model has not read."""
        backend, run_id = await self._get_control_turn(session_id, "withdraw")
        result = await backend.withdraw(run_id, request.id, request.target_ids)
        # Nothing pending is a successful no-op; only all-late is refused.
        status: AgentControlStatus = (
            "too_late" if result.too_late and not result.withdrawn else "withdrawn"
        )
        return AgentControlReceipt(
            id=request.id,
            type=request.type,
            run_id=run_id,
            status=status,
            withdrawn=list(result.withdrawn),
            too_late=list(result.too_late),
        )

    async def _resolve_control_backend(
        self, session_id: uuid.UUID, control: Literal["steer", "withdraw"]
    ) -> tuple[AgentSession, AgentBackend[Any, Any]]:
        """Resolve the session and backend for a control that requires a capability.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatConflictError: If the backend is unavailable or lacks the
                control.
        """
        agent_session = await self._controlled_session(session_id)
        try:
            backend = get_agent_backend(
                agent_session.backend_id, harness_type=agent_session.harness_type
            )
        except TracecatValidationError as e:
            # An unavailable backend controls nothing, like one without the control.
            raise TracecatConflictError(str(e)) from e
        match control:
            case "steer":
                supported, feature = backend.steering, "steering"
            case "withdraw":
                supported, feature = backend.withdrawing, "withdrawing"
        if not supported:
            raise TracecatConflictError(
                f"This agent backend does not support {feature}"
            )
        return agent_session, backend

    async def _get_control_turn(
        self, session_id: uuid.UUID, control: Literal["withdraw"]
    ) -> tuple[AgentBackend[Any, Any], uuid.UUID]:
        """Resolve the backend and running turn a withdraw targets.

        Raises:
            TracecatNotFoundError: If no session exists with this ID.
            TracecatConflictError: If the backend is unavailable or lacks the
                control, or the session has no running turn.
        """
        agent_session, backend = await self._resolve_control_backend(
            session_id, control
        )
        lifecycle, curr_run_id = await self.get_turn_lifecycle(agent_session)
        if lifecycle is not TurnLifecycle.RUNNING or curr_run_id is None:
            raise TracecatConflictError(
                "Agent session does not have an active turn",
                detail={"lifecycle": lifecycle.value},
            )
        return backend, curr_run_id

    @contextlib.asynccontextmanager
    async def _build_agent_config(
        self, agent_session: AgentSession
    ) -> AsyncIterator[AgentConfig]:
        """Build agent configuration for a session based on its entity type.

        Args:
            agent_session: The session to build config for.

        Yields:
            AgentConfig: The configured agent config.

        Raises:
            ValueError: If the session entity type is unsupported.
            TracecatNotFoundError: If required resources are not found.
        """
        agent_svc = AgentManagementService(self.session, self.execution_role)

        if agent_session.entity_type is None:
            # No entity type - use the org's default model
            async with agent_svc.with_model_config() as model_config:
                yield AgentConfig(
                    instructions="",
                    model_name=model_config.name,
                    model_provider=model_config.provider,
                    catalog_id=model_config.catalog_id,
                    actions=agent_session.tools,
                )
            return

        session_entity = AgentSessionEntity(agent_session.entity_type)

        if session_entity is AgentSessionEntity.CASE:
            entity_instructions = await self._entity_to_prompt(agent_session)
            if agent_session.agent_preset_id:
                async with agent_svc.with_preset_config(
                    preset_id=agent_session.agent_preset_id,
                    preset_version_id=agent_session.agent_preset_version_id,
                ) as preset_config:
                    combined_instructions = (
                        f"{preset_config.instructions}\n\n{entity_instructions}"
                        if preset_config.instructions
                        else entity_instructions
                    )
                    config = replace(preset_config, instructions=combined_instructions)
                    yield config
            else:
                # Case chat without preset uses the org's default model
                async with agent_svc.with_model_config() as model_config:
                    yield AgentConfig(
                        instructions=entity_instructions,
                        model_name=model_config.name,
                        model_provider=model_config.provider,
                        catalog_id=model_config.catalog_id,
                        actions=agent_session.tools,
                    )
        elif session_entity is AgentSessionEntity.AGENT_PRESET:
            async with agent_svc.with_preset_config(
                preset_id=agent_session.entity_id,
                preset_version_id=agent_session.agent_preset_version_id,
            ) as preset_config:
                yield preset_config
        elif session_entity is AgentSessionEntity.EXTERNAL_CHANNEL:
            # External channels always execute against the linked preset.
            preset_id = agent_session.agent_preset_id or agent_session.entity_id
            async with agent_svc.with_preset_config(
                preset_id=preset_id,
                preset_version_id=agent_session.agent_preset_version_id,
            ) as preset_config:
                yield preset_config
        elif session_entity is AgentSessionEntity.AGENT_PRESET_BUILDER:
            if agent_session.entity_id is None:
                raise ValueError("Agent preset builder requires entity_id")
            instructions = await self._entity_to_prompt(agent_session)
            try:
                # Tools are resolved via MCP path in the durable workflow
                # (internal tools + bundled registry actions)
                async with agent_svc.with_model_config() as model_config:
                    yield AgentConfig(
                        instructions=instructions,
                        model_name=model_config.name,
                        model_provider=model_config.provider,
                        catalog_id=model_config.catalog_id,
                        actions=None,
                    )
            except TracecatNotFoundError as exc:
                raise ValueError(
                    "Agent preset builder requires a default AI model with valid provider credentials. "
                    "Configure credentials in Workspace settings before chatting."
                ) from exc
        elif session_entity is AgentSessionEntity.WORKSPACE_CHAT:
            # Copilot uses org-level credentials, not workspace credentials
            entity_instructions = await self._entity_to_prompt(agent_session)
            # Always-on platform skills (e.g. workflow management) staged for
            # every entitled workspace-chat session, with or without a preset.
            builtin_skills = await self._resolve_builtin_workspace_chat_skills()
            if agent_session.agent_preset_id:
                async with agent_svc.with_preset_config(
                    preset_id=agent_session.agent_preset_id,
                    preset_version_id=agent_session.agent_preset_version_id,
                ) as preset_config:
                    combined_instructions = (
                        f"{preset_config.instructions}\n\n{entity_instructions}"
                        if preset_config.instructions
                        else entity_instructions
                    )
                    # A preset carries its own actions/namespaces, so it must pass
                    # the same user-scope gate as the no-preset path -- otherwise
                    # attaching a preset (only `agent:execute` is needed) would let
                    # the agent run actions the user lacks scopes for. (`namespaces`
                    # only narrows this set at tool-build time, never widens it, so
                    # filtering `actions` is sufficient.)
                    scoped_actions = (
                        filter_workspace_chat_tools_for_scopes(
                            preset_config.actions, role=self.role
                        )
                        if preset_config.actions is not None
                        else None
                    )
                    config = replace(
                        preset_config,
                        instructions=combined_instructions,
                        actions=scoped_actions,
                        builtin_skills=builtin_skills,
                    )
                    yield config
            else:
                # Copilot without preset uses org-level credentials (default).
                # Always-on defaults merge with session extras at runtime, and
                # any attached MCP integrations resolve into mcp_servers.
                async with agent_svc.with_model_config() as model_config:
                    actions = await self._resolve_workspace_chat_actions(agent_session)
                    mcp_servers = await self._resolve_session_mcp_servers(
                        agent_session, agent_svc
                    )
                    yield AgentConfig(
                        instructions=entity_instructions,
                        model_name=model_config.name,
                        model_provider=model_config.provider,
                        catalog_id=model_config.catalog_id,
                        actions=actions,
                        mcp_servers=mcp_servers,
                        builtin_skills=builtin_skills,
                    )
        elif session_entity in (
            AgentSessionEntity.WORKFLOW,
            AgentSessionEntity.APPROVAL,
        ):
            # Forked reviewer sessions use their history source's preset.
            if agent_session.forked_from_session_id is not None:
                # Forked reviewer sessions use the source preset with no tools.
                # Prepend context - agent should not mention this is a forked session.
                fork_context = (
                    "You do not have access to any tools in this conversation. "
                    "If the user asks you to perform actions, politely decline and "
                    "suggest they start a new workflow if they need to take action.\n\n"
                )
                # Get the history source to check for its preset.
                fork_source = await self.get_session(
                    agent_session.forked_from_session_id
                )
                if fork_source and fork_source.agent_preset_id:
                    # Use the source preset with forked context prepended.
                    async with agent_svc.with_preset_config(
                        preset_id=fork_source.agent_preset_id,
                        preset_version_id=fork_source.agent_preset_version_id,
                    ) as preset_config:
                        combined_instructions = (
                            f"{fork_context}{preset_config.instructions}"
                            if preset_config.instructions
                            else fork_context.strip()
                        )
                        yield AgentConfig(
                            instructions=combined_instructions,
                            model_name=preset_config.model_name,
                            model_provider=preset_config.model_provider,
                            catalog_id=preset_config.catalog_id,
                            actions=[],  # No tools for forked sessions
                            reasoning_effort=preset_config.reasoning_effort,
                        )
                else:
                    # No preset - use org default model with fork context
                    async with agent_svc.with_model_config() as model_config:
                        yield AgentConfig(
                            instructions=fork_context.strip(),
                            model_name=model_config.name,
                            model_provider=model_config.provider,
                            catalog_id=model_config.catalog_id,
                            actions=[],  # No tools for forked sessions
                        )
            elif agent_session.agent_preset_id:
                # Workflow sessions with preset use the preset config
                async with agent_svc.with_preset_config(
                    preset_id=agent_session.agent_preset_id,
                    preset_version_id=agent_session.agent_preset_version_id,
                ) as preset_config:
                    yield preset_config
            else:
                # Workflow without preset uses the org's default model
                async with agent_svc.with_model_config() as model_config:
                    yield AgentConfig(
                        instructions="",
                        model_name=model_config.name,
                        model_provider=model_config.provider,
                        catalog_id=model_config.catalog_id,
                        actions=agent_session.tools,
                    )
        else:
            raise ValueError(
                f"Unsupported session entity type: {agent_session.entity_type}. "
                f"Expected one of: {list(AgentSessionEntity)}"
            )

    async def _entity_to_prompt(self, agent_session: AgentSession) -> str:
        """Get the prompt for a given entity type."""
        entity_type = agent_session.entity_type
        entity_id = agent_session.entity_id

        if entity_type == AgentSessionEntity.CASE:
            # Query directly because CasesService imports the comment invocation
            # queue, whose workflow dependency imports AgentSessionService.
            case = await self.session.scalar(
                select(Case).where(
                    Case.id == entity_id,
                    Case.workspace_id == self.workspace_id,
                )
            )
            if not case:
                raise TracecatNotFoundError(f"Case with ID {entity_id} not found")
            return CaseCopilotPrompts(case=case).instructions
        if entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER:
            agent_preset_service = AgentPresetService(self.session, self.role)
            if not (preset := await agent_preset_service.get_preset(entity_id)):
                raise TracecatNotFoundError(
                    f"Agent preset with ID '{entity_id}' not found"
                )
            prompt = AgentPresetBuilderPrompt(preset=preset)
            return prompt.instructions
        if entity_type == AgentSessionEntity.WORKSPACE_CHAT:
            return WorkspaceCopilotPrompts().instructions
        else:
            raise ValueError(
                f"Unsupported session entity type: {entity_type}. "
                f"Expected one of: {list(AgentSessionEntity)}"
            )

    # =========================================================================
    # Message Retrieval
    # =========================================================================

    async def _visible_history_entries(
        self,
        *,
        session_ids: Sequence[uuid.UUID],
        current_run_id: uuid.UUID | None,
        approval_tool_call_ids: set[str],
        include_active: bool,
        forked_from_session_id: uuid.UUID | None = None,
        forked_from_history_id: int | None = None,
    ) -> list[AgentSessionHistory]:
        """Query the history rows visible to this message read."""
        history_filter = AgentSessionHistory.session_id.in_(session_ids)
        if forked_from_session_id is not None:
            source_filter = AgentSessionHistory.session_id == forked_from_session_id
            if forked_from_history_id is None:
                history_filter = AgentSessionHistory.session_id == session_ids[-1]
            else:
                history_filter = or_(
                    AgentSessionHistory.session_id == session_ids[-1],
                    and_(
                        source_filter,
                        AgentSessionHistory.surrogate_id <= forked_from_history_id,
                    ),
                )
        approval_boundary: int | None = None
        if not include_active and current_run_id is not None and approval_tool_call_ids:
            boundary_stmt = (
                select(
                    AgentSessionHistory.surrogate_id,
                    AgentSessionHistory.content,
                )
                .where(
                    history_filter,
                    AgentSessionHistory.curr_run_id == current_run_id,
                )
                .order_by(AgentSessionHistory.surrogate_id.desc())
            )
            result = await self.session.execute(boundary_stmt)
            for surrogate_id, content in result.tuples():
                inner_message = (content.get("message") or content) if content else {}
                if any(
                    tool_use.get("id") in approval_tool_call_ids
                    for tool_use in self._extract_tool_uses_from_message(inner_message)
                ):
                    approval_boundary = surrogate_id
                    break

        stmt = (
            select(AgentSessionHistory)
            .options(defer(AgentSessionHistory.raw_session_line))
            .where(history_filter)
            .order_by(AgentSessionHistory.surrogate_id)
        )
        if not include_active and current_run_id is not None:
            visible = or_(
                AgentSessionHistory.curr_run_id.is_(None),
                AgentSessionHistory.curr_run_id != current_run_id,
            )
            if approval_boundary is not None:
                visible = or_(
                    visible,
                    and_(
                        AgentSessionHistory.curr_run_id == current_run_id,
                        AgentSessionHistory.surrogate_id <= approval_boundary,
                    ),
                )
            stmt = stmt.where(visible)

        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_messages(
        self,
        session_id: uuid.UUID,
        *,
        kinds: Sequence[MessageKind] | None = None,
        include_active: bool = False,
        with_authors: bool = False,
        name_linked_senders: bool = True,
    ) -> list[ChatMessage]:
        """Retrieve session messages, optionally filtered by message kind.

        For forked sessions, includes parent session messages first.

        Args:
            session_id: The session UUID.
            kinds: Optional list of message kinds to filter by.
            include_active: When True, do not hide the active turn's rows. The
                mid-turn filter exists for live UI reads (the assistant streams
                from Redis). Terminal loads that build ``AgentOutput`` must set
                this True: they run before ``finalize_turn`` clears
                ``curr_run_id``, so the default filter would otherwise omit the
                just-completed turn from the returned ``message_history``.
            with_authors: Name each prompt's sender (name, email). Only web reads
                ask: agent and workflow outputs must not carry them.
            name_linked_senders: With ``with_authors``, name author-less channel
                prompts by their sender's current link. Display only; writes
                that copy an author must pass False.

        Returns:
            List of ChatMessage objects (parent messages + current if forked).
        """
        agent_session = await self.get_session(session_id)
        if not agent_session:
            chat_service = ChatService(self.session, self.role)
            return await chat_service.list_legacy_messages(session_id, kinds=kinds)

        backend = find_agent_backend(agent_session.backend_id)
        if backend is None:
            raise TracecatServiceError(
                "Cannot read session history because its backend is not installed"
            )

        session_ids = [session_id]
        if agent_session.forked_from_session_id:
            if await self.get_session(agent_session.forked_from_session_id) is None:
                raise TracecatNotFoundError(
                    "Fork source session not found in this workspace"
                )
            session_ids.insert(0, agent_session.forked_from_session_id)

        approval_session_ids = list(session_ids)
        ancestor_id = agent_session.spawned_by_session_id
        seen_ancestors: set[uuid.UUID] = set(approval_session_ids)
        # Child and peer approvals are persisted under the root session;
        # walk spawning ancestors (bounded) and let `_render_history_entries`
        # attach only approvals matching this session's own assistant calls.
        for _ in range(4):
            if ancestor_id is None or ancestor_id in seen_ancestors:
                break
            seen_ancestors.add(ancestor_id)
            ancestor = await self.get_session(ancestor_id)
            if ancestor is None:
                break
            approval_session_ids.append(ancestor.id)
            ancestor_id = ancestor.spawned_by_session_id

        approval_result = await self.session.execute(
            select(Approval).where(
                Approval.session_id.in_(approval_session_ids),
                Approval.workspace_id == self.workspace_id,
            )
        )
        approval_by_tool_id = {
            approval.tool_call_id: approval
            for approval in approval_result.scalars().all()
        }
        history = backend.history
        if history is not None:
            entries = await history.load(
                self.session,
                agent_session,
                approval_tool_call_ids=set(approval_by_tool_id),
                include_active=include_active,
            )
            if agent_session.forked_from_session_id is not None:
                entries = [
                    entry
                    for entry in entries
                    if entry.session_id == session_id
                    or (
                        entry.session_id == agent_session.forked_from_session_id
                        and agent_session.forked_from_history_id is not None
                        and entry.surrogate_id <= agent_session.forked_from_history_id
                    )
                ]
        else:
            entries = await self._visible_history_entries(
                session_ids=session_ids,
                current_run_id=agent_session.curr_run_id,
                approval_tool_call_ids=set(approval_by_tool_id),
                include_active=include_active,
                forked_from_session_id=agent_session.forked_from_session_id,
                forked_from_history_id=agent_session.forked_from_history_id,
            )

        created_at_by_surrogate = (
            await self._entry_created_at_by_surrogate(entries)
            if history is not None
            else {}
        )
        messages = self._render_history_entries(
            entries,
            history=history,
            approvals_by_tool_id=approval_by_tool_id,
            authors_by_id=await self._message_authors(entries) if with_authors else {},
            created_at_by_surrogate=created_at_by_surrogate,
            kinds=kinds,
        )
        if with_authors and name_linked_senders:
            await self._name_linked_channel_senders(messages)
        return messages

    async def _received_channel_message(
        self, agent_session: AgentSession, message: ChannelMessage
    ) -> ChatMessage | None:
        """The session's history entry holding ``message`` as a user prompt."""
        history = await self.list_messages(
            agent_session.id, with_authors=True, name_linked_senders=False
        )
        return next(
            (entry for entry in history if entry.channel_message == message), None
        )

    async def _retried_channel_message_author(
        self, agent_session: AgentSession, message: ChannelMessage
    ) -> uuid.UUID | None:
        """Who a Retry of ``message`` credits: its original sender, never the retrier.

        A fork reads its parent's rows, so a Retry there credits nobody.
        """
        if agent_session.forked_from_session_id is not None:
            return None
        received = await self._received_channel_message(agent_session, message)
        return received.author.id if received and received.author else None

    async def _entry_created_at_by_surrogate(
        self, entries: Sequence[AgentSessionHistory]
    ) -> dict[int, datetime]:
        """Look up persisted row timestamps for projected entries that omit created_at."""
        surrogate_ids = {
            surrogate_id
            for entry in entries
            if not isinstance(getattr(entry, "created_at", None), datetime)
            and isinstance(surrogate_id := getattr(entry, "surrogate_id", None), int)
            and not isinstance(surrogate_id, bool)
        }
        if not surrogate_ids:
            return {}
        entry_session_ids = {
            entry_sid
            for entry in entries
            if isinstance(entry_sid := getattr(entry, "session_id", None), uuid.UUID)
        }
        stmt = select(
            AgentSessionHistory.surrogate_id,
            AgentSessionHistory.created_at,
        ).where(
            AgentSessionHistory.workspace_id == self.workspace_id,
            AgentSessionHistory.surrogate_id.in_(surrogate_ids),
        )
        if entry_session_ids:
            stmt = stmt.where(AgentSessionHistory.session_id.in_(entry_session_ids))
        result = await self.session.execute(stmt)
        return {
            surrogate_id: created_at
            for surrogate_id, created_at in result.all()
            if isinstance(surrogate_id, int)
            and not isinstance(surrogate_id, bool)
            and isinstance(created_at, datetime)
        }

    async def _message_authors(
        self, entries: Sequence[AgentSessionHistory]
    ) -> dict[uuid.UUID, MessageAuthor]:
        """The users who sent the entries' user prompts, by ID."""
        author_ids = {entry.author_id for entry in entries if entry.author_id}
        if not author_ids:
            return {}
        users = await self.session.scalars(select(User).where(User.id.in_(author_ids)))  # ty: ignore[missing-attribute]
        return {user.id: MessageAuthor.model_validate(user) for user in users}

    async def _name_linked_channel_senders(self, messages: list[ChatMessage]) -> None:
        """Name author-less channel prompts by their sender's linked Tracecat user.

        Display only: participation still reads the stored ``author_id``.
        """
        by_sender: dict[ChannelIdentity, list[ChatMessage]] = {}
        for message in messages:
            channel = message.channel_message
            if message.author or not channel or not channel.sender.provider_team_id:
                continue
            identity = ChannelIdentity(
                provider=channel.provider.value,
                provider_tenant_id=channel.sender.provider_team_id,
                provider_user_id=channel.sender.provider_user_id,
            )
            by_sender.setdefault(identity, []).append(message)
        members = await linked_members(
            self.session, organization_id=self.organization_id, identities=by_sender
        )
        for identity, user in members.items():
            author = MessageAuthor.model_validate(user)
            for message in by_sender[identity]:
                message.author = author

    def _render_history_entries(
        self,
        entries: Sequence[AgentSessionHistory],
        *,
        approvals_by_tool_id: dict[str, Approval],
        kinds: Sequence[MessageKind] | None,
        history: SessionHistoryAdapter | None = None,
        authors_by_id: Mapping[uuid.UUID, MessageAuthor],
        created_at_by_surrogate: Mapping[int, datetime] | None = None,
    ) -> list[ChatMessage]:
        """Render visible history rows into the interleaved chat timeline."""
        messages: list[ChatMessage] = []
        # Only rows in a hidden continuation chain, not every internal row.
        hidden_chain_uuids: set[str] = set()

        for entry in entries:
            content = history.project(entry) if history is not None else entry.content
            if not content:
                continue

            is_internal = entry.kind == MessageKind.INTERNAL.value
            in_chain = mark_hidden_continuation(
                content, hidden_chain_uuids, internal_row=is_internal
            )
            if is_internal or in_chain:
                continue

            if entry.kind == MessageKind.COMPACTION.value:
                kind = MessageKind.COMPACTION
                if kinds and kind not in kinds:
                    continue

                compaction_data: dict[str, Any] = {"phase": "completed"}
                compact_metadata = content.get("compactMetadata")
                if isinstance(compact_metadata, dict):
                    pre_tokens = compact_metadata.get("preTokens")
                    if isinstance(pre_tokens, int):
                        compaction_data["pre_tokens"] = pre_tokens

                messages.append(
                    ChatMessage(
                        id=str(entry.id),
                        kind=kind,
                        compaction=compaction_data,
                        created_at=_history_entry_time(
                            content, entry, created_at_by_surrogate
                        ),
                    )
                )
                continue

            if entry.kind == MessageKind.CANCELLED.value:
                kind = MessageKind.CANCELLED
                if kinds and kind not in kinds:
                    continue

                reason = content.get("reason")
                raw_tool_call_ids = content.get("tool_call_ids")
                tool_call_ids = [
                    item
                    for item in (
                        raw_tool_call_ids if isinstance(raw_tool_call_ids, list) else []
                    )
                    if isinstance(item, str)
                ]
                cancelled_payload: dict[str, Any] = {
                    "reason": reason if isinstance(reason, str) else None,
                }
                if tool_call_ids:
                    cancelled_payload["tool_call_ids"] = tool_call_ids
                messages.append(
                    ChatMessage(
                        id=str(entry.id),
                        kind=kind,
                        cancelled=cancelled_payload,
                        created_at=_history_entry_time(
                            content, entry, created_at_by_surrogate
                        ),
                    )
                )
                continue

            if entry.kind == MessageKind.PEER_MESSAGE.value:
                kind = MessageKind.PEER_MESSAGE
                if kinds and kind not in kinds:
                    continue
                if isinstance(text := content.get("text"), str):
                    from_peer = content.get("from_peer")
                    raw_sid = content.get("session_id")
                    raw_hop = content.get("hop")
                    messages.append(
                        ChatMessage(
                            id=str(entry.id),
                            kind=kind,
                            peer_message=PeerMessagePayload(
                                from_peer=from_peer
                                if isinstance(from_peer, str) and from_peer
                                else "peer",
                                session_id=_valid_uuid_str(raw_sid),
                                hop=raw_hop
                                if isinstance(raw_hop, int)
                                and not isinstance(raw_hop, bool)
                                else None,
                                text=text,
                            ),
                            created_at=_history_entry_time(
                                content, entry, created_at_by_surrogate
                            ),
                        )
                    )
                continue

            if entry.kind == MessageKind.PEER_NOTICE.value:
                kind = MessageKind.PEER_NOTICE
                if kinds and kind not in kinds:
                    continue
                peer = content.get("peer")
                raw_sid = content.get("session_id")
                raw_status = content.get("status")
                raw_sub = content.get("submission_id")
                raw_chars = content.get("chars")
                raw_excerpt = content.get("excerpt")
                raw_reason = content.get("reason")
                messages.append(
                    ChatMessage(
                        id=str(entry.id),
                        kind=kind,
                        peer_notice=PeerNoticePayload(
                            peer=peer if isinstance(peer, str) and peer else "peer",
                            session_id=_valid_uuid_str(raw_sid),
                            status=raw_status
                            if isinstance(raw_status, str) and raw_status
                            else "unknown",
                            submission_id=raw_sub
                            if isinstance(raw_sub, int)
                            and not isinstance(raw_sub, bool)
                            else None,
                            chars=raw_chars
                            if isinstance(raw_chars, int)
                            and not isinstance(raw_chars, bool)
                            else None,
                            excerpt=raw_excerpt
                            if isinstance(raw_excerpt, str)
                            else None,
                            reason=raw_reason if isinstance(raw_reason, str) else None,
                        ),
                        created_at=_history_entry_time(
                            content, entry, created_at_by_surrogate
                        ),
                    )
                )
                continue

            msg_type = content.get("type")
            if msg_type not in ("user", "assistant"):
                continue
            if kinds and MessageKind.CHAT_MESSAGE not in kinds:
                continue

            inner_message = content.get("message") or content
            sanitized_message = sanitize_message_tool_inputs(inner_message)
            message = ClaudeSDKMessageTA.validate_python(sanitized_message)
            messages.append(
                ChatMessage(
                    id=str(entry.id),
                    message=message,
                    created_at=_history_entry_time(
                        content, entry, created_at_by_surrogate
                    ),
                    channel_message=_channel_message_of(message)
                    if entry.origin == UserMessageOrigin.CHANNEL
                    else None,
                    author=authors_by_id.get(entry.author_id)
                    if entry.author_id and msg_type == "user"
                    else None,
                )
            )

            if msg_type != "assistant":
                continue
            for tool_use in self._extract_tool_uses_from_message(sanitized_message):
                tool_use_id = tool_use.get("id")
                if not tool_use_id or not (
                    approval := approvals_by_tool_id.get(tool_use_id)
                ):
                    continue

                approval_read = ApprovalRead.model_validate(approval)
                messages.append(
                    ChatMessage(
                        id=str(approval.id),
                        kind=MessageKind.APPROVAL_REQUEST,
                        approval=approval_read,
                    )
                )
                if approval.status != ApprovalStatus.PENDING:
                    messages.append(
                        ChatMessage(
                            id=f"{approval.id}-decision",
                            kind=MessageKind.APPROVAL_DECISION,
                            approval=approval_read,
                        )
                    )

        return messages

    @staticmethod
    def _extract_tool_uses_from_message(
        message: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Extract tool_use blocks from a Claude SDK message."""
        content = message.get("content", [])
        if isinstance(content, str):
            return []
        return [
            block
            for block in content
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]

    @classmethod
    def _assistant_row_tool_call_ids(cls, entry: AgentSessionHistory) -> set[str]:
        """Return tool_use IDs on an assistant history row, else empty."""
        if entry.content.get("type") != "assistant":
            return set()
        message = entry.content.get("message", {})
        if not isinstance(message, dict):
            return set()
        return {
            tool_use_id
            for tool_use in cls._extract_tool_uses_from_message(message)
            if isinstance(tool_use_id := tool_use.get("id"), str)
        }

    # =========================================================================
    # Approval Flow: Replace Interrupt Entries
    # =========================================================================

    async def replace_interrupt_with_tool_results(
        self,
        session_id: uuid.UUID,
        tool_results: Sequence[ToolExecutionResult],
    ) -> None:
        """Replace interrupted approval artifacts with a real tool_result entry.

        After approval execution, the session history contains SDK-generated
        interrupt entries (error tool_result, interrupt text, synthetic message).
        This method:
        1. Finds the assistant message with tool_use blocks
        2. Deletes the interrupt entries
        3. Inserts the approved/denied tool_result as the next user entry

        Claude Code must see tool_result immediately after the assistant tool_use
        when it loads the resumed session. If we stream tool_result after the CLI
        starts, the CLI may first append a synthetic no-op assistant entry.

        Args:
            session_id: The session UUID.
            tool_results: Tool execution results (both approved and denied).
        """
        if not tool_results:
            return

        session = await self.get_session(session_id)
        if not session:
            raise TracecatNotFoundError(f"Session {session_id} not found")
        if not session.sdk_session_id:
            raise ValueError(f"Session {session_id} has no sdk_session_id")

        tool_call_ids = {tr.tool_call_id for tr in tool_results}

        # Find the assistant rows containing these tool_uses so we only delete
        # interrupt artifacts that follow the pending tool calls. Claude Code
        # writes parallel tool calls as one assistant JSONL row per tool_use
        # block, with every row of the batch sharing the API message id — so
        # the pending IDs are unioned across rows of one message only; calls
        # from different assistant turns must never be reconciled together.
        # The tool_result entry must be anchored after the LAST such row,
        # which is the first one encountered walking in reverse.
        #
        # `message.id` is best-effort: some SDK rows omit it. When it's
        # present on the anchor row, union any earlier row sharing that id
        # (order-independent). When it's absent, fall back to unioning only
        # immediately adjacent assistant rows with no id of their own — a
        # gap (any non-assistant row, or one that does carry an id) means a
        # different assistant turn has begun.
        history = await self.get_session_history(session_id)
        assistant_entry: AgentSessionHistory | None = None
        anchor_index: int | None = None
        anchor_message_id: str | None = None
        covered_tool_call_ids: set[str] = set()

        for index in range(len(history) - 1, -1, -1):
            entry = history[index]
            row_tool_call_ids = self._assistant_row_tool_call_ids(entry)
            matched = tool_call_ids & row_tool_call_ids
            if not matched:
                if assistant_entry is not None and anchor_message_id is None:
                    # No message id to key off of: an unrelated row breaks
                    # the contiguous run of the current batch.
                    break
                continue

            message = entry.content.get("message", {})
            message_id = message.get("id") if isinstance(message, dict) else None
            message_id = message_id if isinstance(message_id, str) else None

            if assistant_entry is None:
                assistant_entry = entry
                anchor_message_id = message_id
            elif anchor_message_id is not None:
                if message_id != anchor_message_id:
                    continue
            elif (
                anchor_index is None
                or index != anchor_index - 1
                or message_id is not None
            ):
                # Not contiguous with the last unioned row, or this row has
                # its own id - it belongs to a different batch/turn.
                break

            anchor_index = index
            covered_tool_call_ids |= matched
            if tool_call_ids.issubset(covered_tool_call_ids):
                break

        if assistant_entry is None or not tool_call_ids.issubset(covered_tool_call_ids):
            logger.warning(
                "Could not find assistant message(s) with tool_use for continuation",
                session_id=session_id,
                tool_call_ids=tool_call_ids,
                covered_tool_call_ids=covered_tool_call_ids,
            )
            return

        assistant_content = assistant_entry.content
        assistant_uuid = assistant_content.get("uuid")
        if not isinstance(assistant_uuid, str):
            logger.warning(
                "Assistant tool_use entry is missing uuid for continuation",
                session_id=session_id,
                tool_call_ids=tool_call_ids,
            )
            return

        # Delete interrupt entries that follow the assistant message
        await self._delete_interrupt_entries_for_tool_calls(
            session_id, assistant_entry.surrogate_id, tool_call_ids
        )

        # Avoid duplicate tool_result rows if the activity is retried after the
        # replacement has already been committed.
        if await self._has_tool_result_entry_after(
            session_id, assistant_entry.surrogate_id, tool_call_ids
        ):
            await self.session.commit()
            logger.info(
                "Tool_result entry already exists for approval continuation",
                session_id=session_id,
                tool_call_ids=list(tool_call_ids),
            )
            return

        entry_content: dict[str, Any] = {
            "uuid": str(uuid.uuid4()),
            "parentUuid": assistant_uuid,
            "sessionId": session.sdk_session_id,
            "type": "user",
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "cwd": assistant_content.get("cwd") or "/home/agent",
            "version": assistant_content.get("version") or "2.1.85",
            "userType": assistant_content.get("userType") or "external",
            "gitBranch": assistant_content.get("gitBranch") or "",
            "entrypoint": assistant_content.get("entrypoint") or "sdk-py",
            "isSidechain": False,
            "permissionMode": "default",
            "promptId": str(uuid.uuid4()),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": result.tool_call_id,
                        "content": self._serialize_tool_result(result.result),
                        "is_error": result.is_error,
                    }
                    for result in tool_results
                ],
            },
        }
        history_payload = prepare_session_history(entry_content)

        # Tag the inserted tool_result with the active run id so the mid-turn
        # filter hides it alongside its (also active-run-tagged) assistant
        # tool_use row. A NULL tag would leave this row visible while the
        # matching tool_use stays hidden, rendering a dangling/duplicate tool
        # result on a mid-turn DB reload until terminal cleanup. Terminal nulls
        # curr_run_id, at which point both rows become visible together.
        self.session.add(
            AgentSessionHistory(
                session_id=session_id,
                workspace_id=self.workspace_id,
                content=history_payload.content,
                raw_session_line=history_payload.raw_session_line,
                kind=MessageKind.CHAT_MESSAGE.value,
                curr_run_id=session.curr_run_id,
            )
        )
        await self.session.commit()

        logger.info(
            "Replaced interrupt entries with tool_result",
            session_id=session_id,
            tool_call_ids=list(tool_call_ids),
            parent_uuid=assistant_uuid,
        )

    async def _has_tool_result_entry_after(
        self,
        session_id: uuid.UUID,
        assistant_surrogate_id: int,
        tool_call_ids: set[str],
    ) -> bool:
        """Return True when all approval tool calls already have real results.

        This is the idempotency guard for approval reconciliation retries. SDK
        approval interrupts also write error `tool_result` blocks, so those
        placeholder rows must be ignored here; otherwise a retry could mistake
        stale interrupt state for the approved/denied tool execution result.
        """
        if not tool_call_ids:
            return False

        # Only user messages with list content can contain Anthropic
        # `tool_result` blocks. Treat other content shapes as empty so malformed
        # or text-only rows cannot satisfy the idempotency check.
        message_content = AgentSessionHistory.content["message"]["content"]
        message_content_array = case(
            (func.jsonb_typeof(message_content) == "array", message_content),
            else_=literal([], type_=JSONB),
        )
        content_blocks = (
            func.jsonb_array_elements(message_content_array)
            .table_valued(column("value", JSONB))
            .alias("content_block")
        )
        block = content_blocks.c.value

        # The SDK writes approval-interrupt placeholders as error tool_results
        # for the same tool_use IDs. Those rows should be deleted/replaced, not
        # treated as the real reconciled tool result.
        block_text = func.lower(func.btrim(block["content"].astext))
        is_approval_interrupt = and_(
            block["is_error"].astext == "true",
            or_(
                block_text == APPROVAL_INTERRUPT_CONTENT_EXACT,
                *(
                    block_text.contains(marker)
                    for marker in APPROVAL_INTERRUPT_CONTENT_MARKERS
                ),
            ),
        )
        # A multi-tool approval continuation is only reconciled once every
        # pending tool_use has a non-placeholder result after the assistant row.
        matching_tool_result_count = (
            select(func.count(func.distinct(block["tool_use_id"].astext)))
            .select_from(content_blocks)
            .where(
                block["type"].astext == "tool_result",
                block["tool_use_id"].astext.in_(tool_call_ids),
                ~is_approval_interrupt,
            )
            .correlate(AgentSessionHistory)
            .scalar_subquery()
        )

        stmt = (
            select(literal(True))
            .where(
                AgentSessionHistory.workspace_id == self.workspace_id,
                AgentSessionHistory.session_id == session_id,
                AgentSessionHistory.surrogate_id > assistant_surrogate_id,
                AgentSessionHistory.content["type"].astext == "user",
                matching_tool_result_count == len(tool_call_ids),
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is True

    async def _delete_interrupt_entries_for_tool_calls(
        self,
        session_id: uuid.UUID,
        assistant_surrogate_id: int,
        tool_call_ids: set[str],
    ) -> None:
        """Delete interrupt entries that follow the assistant tool_use message.

        Entries to delete:
        1. Error tool_result: type="user", content has tool_result with is_error=true
        2. Interrupt text: type="user", content contains "[Request interrupted"
        3. Synthetic: type="assistant", message.model="<synthetic>"

        Args:
            session_id: The session UUID.
            assistant_surrogate_id: The surrogate_id of the assistant message with tool_use.
            tool_call_ids: Set of tool_call_ids we're replacing.
        """
        # Get entries after the assistant message
        stmt = (
            select(AgentSessionHistory)
            .where(
                AgentSessionHistory.session_id == session_id,
                AgentSessionHistory.surrogate_id > assistant_surrogate_id,
            )
            .order_by(AgentSessionHistory.surrogate_id)
        )
        result = await self.session.execute(stmt)
        entries = list(result.scalars().all())

        entries_to_delete: list[AgentSessionHistory] = []

        for entry in entries:
            content = entry.content
            if not content:
                continue

            msg_type = content.get("type")
            message = content.get("message", {})
            msg_content = message.get("content", [])

            # Check for error tool_result or interrupt text in user messages
            if msg_type == "user" and isinstance(msg_content, list):
                for block in msg_content:
                    if not isinstance(block, dict):
                        continue
                    # Check for error tool_result matching our tool_call_ids
                    if is_approval_interrupt_tool_result(block, tool_call_ids):
                        entries_to_delete.append(entry)
                        break
                    # Check for interrupt text
                    if block.get(
                        "type"
                    ) == "text" and "[Request interrupted" in block.get("text", ""):
                        entries_to_delete.append(entry)
                        break

            # Check for synthetic assistant message
            elif msg_type == "assistant" and message.get("model") == "<synthetic>":
                entries_to_delete.append(entry)

        # Delete the identified entries
        if entries_to_delete:
            ids_to_delete = [e.id for e in entries_to_delete]
            delete_stmt = delete(AgentSessionHistory).where(
                AgentSessionHistory.id.in_(ids_to_delete)
            )
            await self.session.execute(delete_stmt)

            logger.info(
                "Deleted interrupt entries",
                session_id=session_id,
                deleted_count=len(entries_to_delete),
                deleted_ids=[str(id) for id in ids_to_delete],
            )

    @staticmethod
    def _serialize_tool_result(result: Any) -> str:
        """Serialize a tool result to Claude's string tool_result content."""
        if isinstance(result, str):
            return result
        try:
            return orjson.dumps(result).decode("utf-8")
        except (TypeError, ValueError):
            return str(result)

    # =========================================================================
    # Session Forking (for post-decision agent interactions)
    # =========================================================================

    async def fork_session(
        self,
        source_session_id: uuid.UUID,
        *,
        entity_type: AgentSessionEntity | None = None,
        spawned_by_session_id: uuid.UUID | None = None,
    ) -> AgentSession:
        """Create a forked session from a parent session.

        Forked sessions allow users to continue interacting with an agent
        after making approval decisions, to ask for context or clarification.

        Args:
            source_session_id: The ID of the session whose history is forked.
            spawned_by_session_id: Optional session that spawned the forked child.
            entity_type: Override entity type for the forked session. If None,
                inherits from parent. Use APPROVAL for inbox forks to hide
                from main chat list.

        Returns:
            The newly created forked AgentSession.

        Raises:
            TracecatNotFoundError: If the parent session is not found.
            EntitlementRequired: If the source session's backend needs an
                entitlement the organization lacks.
            ImportedSessionReadOnlyError: If a case import created the source.
        """
        history_boundary = (
            select(func.max(AgentSessionHistory.surrogate_id))
            .where(AgentSessionHistory.session_id == AgentSession.id)
            .scalar_subquery()
        )
        # Capture identity and history from one database snapshot. Refresh any
        # source object loaded earlier by the route's authorization checks too.
        result = await self.session.execute(
            select(AgentSession, history_boundary)
            .where(
                AgentSession.id == source_session_id,
                AgentSession.workspace_id == self.workspace_id,
            )
            .execution_options(populate_existing=True)
        )
        captured = result.tuples().one_or_none()
        if captured is None:
            raise TracecatNotFoundError(
                f"Source session with ID {source_session_id} not found"
            )
        source, boundary = captured
        if source.imported_at is not None:
            raise ImportedSessionReadOnlyError(
                "Imported chat sessions are read-only and cannot be forked"
            )
        if (
            spawned_by_session_id is not None
            and await self.get_session(spawned_by_session_id) is None
        ):
            raise TracecatNotFoundError("Parent session not found in this workspace")

        # An approval fork inherits its source's backend under the preview
        # entitlement alone; a fork that stays on its source's surface needs
        # what that surface needs.
        await require_backend_entitlement(
            self.session,
            self.organization_id,
            source.backend_id,
            entity_type=entity_type or AgentSessionEntity(source.entity_type),
        )
        backend = get_agent_backend(source.backend_id, harness_type=source.harness_type)

        # Forked sessions are read-only "reviewer" sessions.
        forked_session = AgentSession(
            workspace_id=self.workspace_id,
            # Metadata - inherit from parent, except entity_type if overridden
            title=f"{source.title} (continued)",
            created_by=self.role.user_id,
            entity_type=entity_type.value if entity_type else source.entity_type,
            entity_id=source.entity_id,
            channel_context=source.channel_context,
            tools=[],
            agent_preset_id=None,
            # Harness - inherit from parent
            backend_id=source.backend_id,
            harness_type=source.harness_type,
            # Fork reference
            spawned_by_session_id=spawned_by_session_id,
            parent_session_id=source_session_id,  # Dual-write for older app versions.
            forked_from_session_id=source_session_id,
            forked_from_history_id=boundary,
            forked_from_sdk_session_id=source.sdk_session_id,
        )
        self.session.add(forked_session)
        await self.session.flush()
        await backend.prepare_fork(
            SessionForkContext(
                db=self.session, parent=source, fork=forked_session, role=self.role
            )
        )
        await self.session.commit()
        await self.session.refresh(forked_session)

        logger.info(
            "Created forked session",
            forked_session_id=forked_session.id,
            forked_from_session_id=source_session_id,
            spawned_by_session_id=spawned_by_session_id,
        )

        return forked_session
