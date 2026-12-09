"""Temporal activities for agent session management.

These activities handle:
- Loading session history from DB for runtime resume
- Persisting session history from runtime for durability (atomic with chat messages)
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from temporalio import activity

from tracecat.agent.backends.registry import DEFAULT_AGENT_BACKEND
from tracecat.agent.channel_notifier import (
    TURN_STARTED_PUSH_BUDGET,
    RunUpdate,
    is_channel_linked,
    push_updates,
    turn_started_updates,
)
from tracecat.agent.common.stream_types import HarnessType, UnifiedStreamEvent
from tracecat.agent.error_policy import (
    agent_preparation_failed,
    agent_session_initialization_failed,
    invalid_agent_configuration,
)
from tracecat.agent.executor.schemas import ToolExecutionResult
from tracecat.agent.session.schemas import AgentSessionCreate
from tracecat.agent.session.service import (
    AgentSessionService,
    AutoTitlePlan,
    complete_auto_title,
    refuse_channel_envelope,
)
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.stream.artifacts import artifact_stream_event
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.feed import SessionFeedEventType, publish_session_event
from tracecat.agent.subagents import ResolvedAgentsConfig
from tracecat.artifacts.bindings import artifact_side_effects_for_tool_result
from tracecat.artifacts.resolution import resolve_artifact_side_effects
from tracecat.auth.types import Role
from tracecat.chat.schemas import ChatMessage
from tracecat.contexts import ctx_role
from tracecat.db.models import AgentSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.logger import logger
from tracecat.runtime.errors import RuntimeErrorClassification
from tracecat.storage.object import StoredObject, retrieve_stored_object
from tracecat.temporal.errors import (
    activity_error_boundary,
    raise_application_error_from_classification,
    raise_wrapped_application_error,
)
from tracecat.triggers.chain import TriggerChain


class CreateSessionInput(BaseModel):
    """Input for create_session_activity."""

    role: Role
    session_id: uuid.UUID
    require_existing: bool = False
    # Entity context
    entity_type: AgentSessionEntity
    entity_id: uuid.UUID
    # Session config
    title: str = "New Chat"
    created_by: uuid.UUID | None = None
    tools: list[str] | None = None
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    agents_binding: ResolvedAgentsConfig | None = None
    # Old workflow histories and queued activities retain session-wide binding
    # validation. New turns freeze dependencies in Temporal activity results.
    enforce_session_agents_binding: bool = True
    harness_type: HarnessType = HarnessType.CLAUDE_CODE
    # Workflow run tracking (for approval lookups)
    curr_run_id: uuid.UUID | None = None
    # First user prompt for best-effort auto-title
    initial_user_prompt: str | None = None
    # The run that first sent a retried prompt; its channel mirror keeps that id.
    prompt_run_id: uuid.UUID | None = None
    # The calling workflow run's trigger chain, for a session this creates.
    trigger_chain: TriggerChain = Field(default_factory=list)
    # The calling workflow run, recorded on the session.
    source_wf_exec_id: str | None = None
    # Generation counter frozen during prep before any retry. None is reserved
    # for pre-patch workflow histories and preserves the legacy write path.
    expected_turn_generation: int | None = None


class CreateSessionResult(BaseModel):
    """Result from create_session_activity."""

    session_id: uuid.UUID
    success: bool
    error: str | None = None
    channel_linked: bool = False
    # Temporal workflow_run_id recorded on agent_session.turn_claim_run_id by
    # the atomic claim. Preserved in workflow history so a Temporal reset after
    # create_session_activity still passes the original claim token on finalize.
    claim_run_id: str | None = None


class PendingToolResult(BaseModel):
    """Pending tool execution result that preserves approval ordering."""

    tool_call_id: str
    tool_name: str
    tool_input: dict[str, Any] | None = None
    stored_result: StoredObject | None = None
    raw_result: Any = None
    is_error: bool = False


class ReconcileToolResultsInput(BaseModel):
    """Input for reconciling approved tool results back into agent state."""

    session_id: uuid.UUID
    workspace_id: uuid.UUID
    role: Role
    pending_results: list[PendingToolResult]
    active_stream_id: uuid.UUID | None = None


class ReconcileToolResultsResult(BaseModel):
    """Result from reconciling approved tool results."""

    results: list[ToolExecutionResult]


class LoadSessionInput(BaseModel):
    """Input for load_session_activity."""

    role: Role
    session_id: uuid.UUID


class LoadSessionResult(BaseModel):
    """Result from load_session_activity."""

    found: bool
    sdk_session_id: str | None = None
    # Legacy replay compatibility only. New activity executions do not populate
    # SDK JSONL across Temporal boundaries.
    sdk_session_data: str | None = Field(default=None, deprecated=True)
    is_fork: bool = False  # If True, runtime should use fork_session=True with SDK
    agents_binding: ResolvedAgentsConfig | None = None
    has_resume_state: bool = False
    turn_generation: int | None = None
    error: str | None = None


class LoadSessionMessagesInput(BaseModel):
    """Input for load_session_messages_activity."""

    role: Role
    session_id: uuid.UUID


class LoadSessionMessagesResult(BaseModel):
    """Result from load_session_messages_activity."""

    messages: list[ChatMessage] | None = None
    error: str | None = None


def _create_session_platform_error(error: Exception) -> RuntimeErrorClassification:
    """Classify unexpected platform I/O failures initializing a session as retryable."""
    return agent_session_initialization_failed(error, retryable=True)


@activity.defn
async def create_session_activity(input: CreateSessionInput) -> CreateSessionResult:
    """Create or get an existing agent session in the database.

    This is called at the start of an agent workflow to establish
    the session record that will track the agent's execution.
    Idempotent - safe to call multiple times for the same session_id.

    If curr_run_id is provided, it will be set on the session to enable
    approval submission to locate the running workflow. When
    ``expected_turn_generation`` is supplied, the claim is fenced atomically
    on ``(turn_generation, turn_claim_run_id)`` so retries after an ambiguous
    commit succeed while stale or post-clear retries fail non-retryably.
    """
    ctx_role.set(input.role)
    # (workspace_id, stream_id) of a run to announce once its buffer is reset.
    started: tuple[uuid.UUID, uuid.UUID | None] | None = None
    claimed_run_id: str | None = None
    auto_title_plan: AutoTitlePlan | None = None
    created = False
    claimed_at_create = False

    with activity_error_boundary(_create_session_platform_error):
        try:
            async with AgentSessionService.with_session(role=input.role) as service:
                if input.require_existing:
                    agent_session = await service.get_session(input.session_id)
                    if agent_session is None:
                        raise_application_error_from_classification(
                            invalid_agent_configuration()
                        )
                    # A workflow continuing a session must not write a channel card into it.
                    refuse_channel_envelope(input.initial_user_prompt or "")
                    created = False
                else:
                    if (
                        input.curr_run_id is not None
                        and input.expected_turn_generation is not None
                    ):
                        if input.expected_turn_generation == 0:
                            initial_claim_run_id = activity.info().workflow_run_id
                            (
                                agent_session,
                                created,
                            ) = await service.get_or_create_session(
                                AgentSessionCreate(
                                    id=input.session_id,
                                    # This activity belongs to the built-in durable workflow,
                                    # so the sessions it creates run on that backend.
                                    backend_id=DEFAULT_AGENT_BACKEND,
                                    title=input.title,
                                    created_by=input.created_by,
                                    entity_type=input.entity_type,
                                    entity_id=input.entity_id,
                                    tools=input.tools,
                                    agent_preset_id=input.agent_preset_id,
                                    agent_preset_version_id=input.agent_preset_version_id,
                                    harness_type=input.harness_type,
                                ),
                                agents_binding=input.agents_binding,
                                persist_agents_binding=input.enforce_session_agents_binding,
                                trigger_chain=input.trigger_chain,
                                source_wf_exec_id=input.source_wf_exec_id,
                                curr_run_id=input.curr_run_id,
                                turn_generation=1,
                                turn_claim_run_id=initial_claim_run_id,
                            )
                            if created:
                                claimed_at_create = True
                                claimed_run_id = initial_claim_run_id
                                started = (
                                    agent_session.workspace_id,
                                    agent_session.active_stream_id,
                                )
                        else:
                            agent_session = await service.get_session(input.session_id)
                            if agent_session is None:
                                raise_application_error_from_classification(
                                    invalid_agent_configuration()
                                )
                            created = False
                    else:
                        agent_session, created = await service.get_or_create_session(
                            AgentSessionCreate(
                                id=input.session_id,
                                # This activity belongs to the built-in durable workflow,
                                # so the sessions it creates run on that backend.
                                backend_id=DEFAULT_AGENT_BACKEND,
                                title=input.title,
                                created_by=input.created_by,
                                entity_type=input.entity_type,
                                entity_id=input.entity_id,
                                tools=input.tools,
                                agent_preset_id=input.agent_preset_id,
                                agent_preset_version_id=input.agent_preset_version_id,
                                harness_type=input.harness_type,
                            ),
                            agents_binding=input.agents_binding,
                            persist_agents_binding=input.enforce_session_agents_binding,
                            trigger_chain=input.trigger_chain,
                            source_wf_exec_id=input.source_wf_exec_id,
                        )

                # This activity belongs to the built-in durable workflow. Never let
                # a caller-supplied session ID redirect a different backend's session.
                if (
                    agent_session.backend_id or DEFAULT_AGENT_BACKEND
                ) != DEFAULT_AGENT_BACKEND or (
                    agent_session.harness_type is not None
                    and agent_session.harness_type != input.harness_type
                ):
                    raise_application_error_from_classification(
                        invalid_agent_configuration()
                    )

                # Legacy workflows reconcile bindings on pre-existing sessions.
                # New turns bypass this session-wide contract. Chat-created
                # sessions may be inserted before the durable workflow resolves the
                # current preset's subagent bindings, so a fresh session can have a
                # NULL binding even though this run already has a concrete binding.
                # Backfill that first-run case. Once an SDK session exists, or the
                # row forks from a parent SDK history, the binding is part of the
                # resumable runtime topology and explicit mismatches must continue
                # to fail.
                backfill_agents_binding: dict[str, Any] | None = None
                if not created and input.enforce_session_agents_binding:
                    empty_agents_binding = ResolvedAgentsConfig()
                    requested_agents_binding = (
                        input.agents_binding or empty_agents_binding
                    )
                    if agent_session.agents_binding is None:
                        has_resume_state = (
                            agent_session.sdk_session_id is not None
                            or agent_session.forked_from_session_id is not None
                        )
                        should_backfill_agents_binding = (
                            input.agents_binding is not None and not has_resume_state
                        )
                        stored_agents_binding = (
                            requested_agents_binding
                            if should_backfill_agents_binding
                            else empty_agents_binding
                        )
                    else:
                        stored_agents_binding = ResolvedAgentsConfig.model_validate(
                            agent_session.agents_binding
                        )
                        should_backfill_agents_binding = False

                    if stored_agents_binding != requested_agents_binding:
                        # Non-retryable: retrying with the same mismatched input
                        # will deterministically fail; surface to the caller.
                        raise_application_error_from_classification(
                            invalid_agent_configuration()
                        )
                    if should_backfill_agents_binding:
                        backfill_agents_binding = stored_agents_binding.model_dump(
                            mode="json"
                        )

                # Set curr_run_id if provided (for workflow-initiated sessions) and
                # clear any prior error. Clearing last_error here is what makes the
                # previous run's error irrelevant once a new turn starts.
                if input.curr_run_id is not None and not claimed_at_create:
                    if input.expected_turn_generation is None:
                        # Pre-patch replay / legacy input: preserve the legacy write
                        # while still advancing turn_generation for concurrent patched turns.
                        if backfill_agents_binding is not None:
                            agent_session.agents_binding = backfill_agents_binding
                        agent_session.curr_run_id = input.curr_run_id
                        agent_session.last_error = None
                        agent_session.turn_generation = AgentSession.turn_generation + 1
                        agent_session.turn_claim_run_id = None
                        # A continued session takes the run's chain in the same commit
                        # as the turn claim, after every check above passed.
                        if not created:
                            service.stage_trigger_chain(
                                agent_session, input.trigger_chain
                            )
                            service.stage_source_run(
                                agent_session, input.source_wf_exec_id
                            )
                        service.session.add(agent_session)
                        await service.session.commit()
                        started = (
                            agent_session.workspace_id,
                            agent_session.active_stream_id,
                        )
                    else:
                        claim_run_id = activity.info().workflow_run_id
                        claim_values: dict[str, Any] = {
                            "curr_run_id": input.curr_run_id,
                            "last_error": None,
                            "turn_generation": AgentSession.turn_generation + 1,
                            "turn_claim_run_id": claim_run_id,
                        }
                        if backfill_agents_binding is not None:
                            claim_values["agents_binding"] = backfill_agents_binding
                        if not created:
                            if input.trigger_chain and list(
                                agent_session.trigger_chain
                            ) != list(input.trigger_chain):
                                claim_values["trigger_chain"] = list(
                                    input.trigger_chain
                                )
                            if (
                                input.source_wf_exec_id is not None
                                and agent_session.source_wf_exec_id
                                != input.source_wf_exec_id
                            ):
                                claim_values["source_wf_exec_id"] = (
                                    input.source_wf_exec_id
                                )
                        claim_stmt = (
                            update(AgentSession)
                            .where(
                                AgentSession.id == input.session_id,
                                AgentSession.workspace_id == service.workspace_id,
                                AgentSession.turn_generation
                                == input.expected_turn_generation,
                            )
                            .values(**claim_values)
                            .returning(
                                AgentSession.workspace_id,
                                AgentSession.active_stream_id,
                            )
                        )
                        claimed_row = (
                            await service.session.execute(claim_stmt)
                        ).one_or_none()
                        await service.session.commit()
                        if claimed_row is not None:
                            claimed_run_id = claim_run_id
                            started = (
                                claimed_row.workspace_id,
                                claimed_row.active_stream_id,
                            )
                        else:
                            current_row = (
                                await service.session.execute(
                                    select(
                                        AgentSession.turn_claim_run_id,
                                        AgentSession.workspace_id,
                                        AgentSession.active_stream_id,
                                    ).where(
                                        AgentSession.id == input.session_id,
                                        AgentSession.workspace_id
                                        == service.workspace_id,
                                    )
                                )
                            ).one_or_none()
                            if (
                                current_row is not None
                                and current_row.turn_claim_run_id == claim_run_id
                            ):
                                claimed_run_id = claim_run_id
                                started = (
                                    current_row.workspace_id,
                                    current_row.active_stream_id,
                                )
                            else:
                                raise_application_error_from_classification(
                                    invalid_agent_configuration()
                                )
                elif backfill_agents_binding is not None:
                    agent_session.agents_binding = backfill_agents_binding
                    service.session.add(agent_session)
                    await service.session.commit()

                # Avoid duplicate title generation when run_turn already attempted
                # first-prompt auto-title before spawning this workflow. Automated
                # workflow sessions keep the workflow title and skip LLM titling.
                if (
                    created
                    and input.initial_user_prompt is not None
                    and input.entity_type is not AgentSessionEntity.WORKFLOW
                ):
                    try:
                        auto_title_plan = await service.prepare_auto_title(
                            agent_session,
                            input.initial_user_prompt,
                            expected_title=agent_session.title,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to prepare agent session auto-title",
                            session_id=str(input.session_id),
                            error=str(e),
                        )
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_session_initialization_failed(
                    exc, retryable=False
                ),
                include_implicit_context=False,
            )
        except (
            TracecatAuthorizationError,
            TracecatNotFoundError,
            TracecatValidationError,
        ) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )

        linked = await is_channel_linked(input.role, input.session_id)

    if auto_title_plan is not None:
        try:
            await complete_auto_title(auto_title_plan)
        except Exception as e:
            logger.warning(
                "Failed to complete agent session auto-title",
                session_id=str(input.session_id),
                error=str(e),
            )

    if created:
        logger.info(
            "Created agent session",
            session_id=input.session_id,
            entity_type=input.entity_type,
            entity_id=input.entity_id,
        )
    else:
        logger.debug(
            "Agent session already exists",
            session_id=input.session_id,
        )

    # Initialize the Redis stream cursor so GET /stream returns events
    # instead of 204. Chat sessions do this in send_message before the
    # SSE response starts; workflow-based ai.* sessions must do it here,
    # before the executor activity runs, so the frontend can connect as
    # soon as it sees the session ID in the workflow history.
    # Skip for require_existing (approval continuations) — they resume
    # mid-stream and must not clear the existing Redis buffer.
    if not input.require_existing and input.role.workspace_id is not None:
        try:
            stream = await AgentStream.new(
                session_id=input.session_id,
                workspace_id=input.role.workspace_id,
            )
            await stream.clear_buffer()
        except Exception as e:
            logger.warning(
                "Failed to clear agent session stream buffer",
                session_id=str(input.session_id),
                error=str(e),
            )

    # After the buffer reset, so an attaching tab never replays the last run.
    if started is not None and input.curr_run_id is not None:
        workspace_id, stream_id = started
        try:
            await publish_session_event(
                workspace_id=workspace_id,
                session_id=input.session_id,
                type=SessionFeedEventType.RUN_STARTED,
                run_id=input.curr_run_id,
                stream_id=stream_id,
            )
        except Exception as e:
            logger.warning(
                "Failed to publish agent session RUN_STARTED event",
                session_id=str(input.session_id),
                run_id=str(input.curr_run_id),
                error=str(e),
            )

    if linked and input.curr_run_id is not None:
        # A workflow continuing an existing session relays no prompt; a new message does.
        prompt = None if input.require_existing else input.initial_user_prompt
        try:
            await push_updates(
                input.role,
                turn_started_updates(
                    input.role,
                    input.session_id,
                    input.curr_run_id,
                    prompt,
                    prompt_run_id=input.prompt_run_id,
                ),
                budget=TURN_STARTED_PUSH_BUDGET,
            )
        except Exception as e:
            logger.warning(
                "Failed to push agent session turn-started updates",
                session_id=str(input.session_id),
                run_id=str(input.curr_run_id),
                error=str(e),
            )
    return CreateSessionResult(
        session_id=input.session_id,
        success=True,
        channel_linked=linked,
        claim_run_id=claimed_run_id,
    )


async def load_session_metadata(
    service: AgentSessionService,
    session_id: uuid.UUID,
) -> LoadSessionResult:
    """Load lightweight agent session resume metadata on an open service session."""
    agent_session = await service.get_session(session_id)

    if agent_session is None:
        return LoadSessionResult(found=False, turn_generation=0)

    is_fork = False
    sdk_session_id = agent_session.sdk_session_id
    agents_binding = (
        ResolvedAgentsConfig.model_validate(agent_session.agents_binding)
        if agent_session.agents_binding is not None
        else None
    )
    has_resume_state = (
        agent_session.sdk_session_id is not None
        or agent_session.forked_from_session_id is not None
    )

    # For forked sessions, only fork on the first turn (when child has
    # no sdk_session_id yet). Subsequent turns resume the child's own
    # SDK session normally.
    if (
        agent_session.forked_from_session_id is not None
        and agent_session.sdk_session_id is None
    ):
        fork_source = await service.get_session(agent_session.forked_from_session_id)
        if fork_source is None:
            logger.warning(
                "Forked session references non-existent source",
                session_id=session_id,
                forked_from_session_id=agent_session.forked_from_session_id,
            )
            return LoadSessionResult(
                found=True,
                agents_binding=agents_binding,
                has_resume_state=has_resume_state,
                turn_generation=agent_session.turn_generation,
            )
        sdk_session_id = agent_session.forked_from_sdk_session_id
        is_fork = sdk_session_id is not None

    return LoadSessionResult(
        found=True,
        sdk_session_id=sdk_session_id,
        is_fork=is_fork,
        agents_binding=agents_binding,
        has_resume_state=has_resume_state,
        turn_generation=agent_session.turn_generation,
    )


def _load_session_platform_error(error: Exception) -> RuntimeErrorClassification:
    """Classify unexpected platform I/O failures loading session metadata as retryable."""
    return agent_preparation_failed(error, retryable=True)


@activity.defn
async def load_session_activity(input: LoadSessionInput) -> LoadSessionResult:
    """Load lightweight agent session resume metadata.

    The full SDK JSONL history is loaded inside run_agent_activity. Keeping this
    activity metadata-only avoids carrying joined session history through
    Temporal workflow/activity payloads while preserving workflow command shape.
    """
    ctx_role.set(input.role)

    with activity_error_boundary(_load_session_platform_error):
        try:
            async with AgentSessionService.with_session(role=input.role) as service:
                return await load_session_metadata(service, input.session_id)
        except ValidationError as exc:
            raise_wrapped_application_error(
                exc,
                fallback_classification=agent_preparation_failed(exc, retryable=False),
                include_implicit_context=False,
            )
        except (
            TracecatAuthorizationError,
            TracecatNotFoundError,
            TracecatValidationError,
        ) as exc:
            raise_application_error_from_classification(
                invalid_agent_configuration(exc)
            )


@activity.defn
async def load_session_messages_activity(
    input: LoadSessionMessagesInput,
) -> LoadSessionMessagesResult:
    """Load the full chat message history for a completed agent session."""
    ctx_role.set(input.role)

    try:
        async with AgentSessionService.with_session(role=input.role) as service:
            # Terminal load: this runs before finalize_turn clears curr_run_id,
            # so include the just-completed turn's rows in message_history.
            messages = await service.list_messages(
                input.session_id, include_active=True
            )
        return LoadSessionMessagesResult(messages=messages)

    except Exception as e:
        logger.warning(
            "Failed to load agent session messages",
            session_id=str(input.session_id),
            error=str(e),
        )
        raise


@activity.defn
async def reconcile_tool_results_activity(
    input: ReconcileToolResultsInput,
) -> ReconcileToolResultsResult:
    """Materialize executor results and clean interrupted approval state."""
    ctx_role.set(input.role)
    results: list[ToolExecutionResult] = []
    stream = await AgentStream.new(
        session_id=input.session_id,
        workspace_id=input.workspace_id,
        stream_id=input.active_stream_id,
    )

    for pending in input.pending_results:
        try:
            if pending.stored_result is not None:
                output = await retrieve_stored_object(pending.stored_result)
                is_error = False
            else:
                output = pending.raw_result
                is_error = pending.is_error
        except Exception as e:
            logger.exception(
                "Failed to materialize tool result",
                tool_call_id=pending.tool_call_id,
                tool_name=pending.tool_name,
                error=str(e),
            )
            raise

        result = ToolExecutionResult(
            tool_call_id=pending.tool_call_id,
            tool_name=pending.tool_name,
            result=output,
            is_error=is_error,
        )
        results.append(result)
        await stream.append(
            UnifiedStreamEvent.tool_result_event(
                tool_call_id=result.tool_call_id,
                tool_name=result.tool_name,
                output=result.result,
                is_error=result.is_error,
            )
        )
        artifact_effects = list(
            artifact_side_effects_for_tool_result(
                tool_name=result.tool_name,
                tool_input=pending.tool_input,
                tool_output=result.result,
                is_error=result.is_error,
                tool_call_id=result.tool_call_id,
            )
        )
        if artifact_effects:
            try:
                async with AgentSessionService.with_session(role=input.role) as service:
                    artifact_effects = await resolve_artifact_side_effects(
                        artifact_effects,
                        session=service.session,
                        role=service.role,
                    )
                    if artifact_effects:
                        await service.apply_artifact_side_effects(
                            input.session_id,
                            artifact_effects,
                        )
            except Exception as e:
                logger.warning(
                    "Failed to persist artifact side effects",
                    session_id=input.session_id,
                    tool_call_id=result.tool_call_id,
                    error=str(e),
                )
                raise

        for artifact_effect in artifact_effects:
            await stream.append(
                artifact_stream_event(artifact_effect.op, artifact_effect.artifact)
            )

    if results:
        async with AgentSessionService.with_session(role=input.role) as service:
            await service.replace_interrupt_with_tool_results(
                input.session_id,
                results,
            )

    return ReconcileToolResultsResult(results=results)


class FinalizeTurnInput(BaseModel):
    """Input for finalize_turn_activity."""

    role: Role
    session_id: uuid.UUID
    run_id: uuid.UUID
    # Defaults preserve old workflow inputs while workers roll. New workflows
    # set emit_terminal_done=True and pass their captured per-turn stream ID.
    active_stream_id: uuid.UUID | None = None
    emit_terminal_done: bool = False
    # Pushed before the release, so the reply posts before the next turn starts.
    channel_updates: list[RunUpdate] = Field(default_factory=list)
    # Claim token recorded by create_session_activity. Preserved across Temporal
    # resets after creation so the reset execution still matches turn_claim_run_id.
    claim_run_id: str | None = None


class FinalizeTurnResult(BaseModel):
    """Result describing whether this worker emitted the terminal stream marker."""

    terminal_done_emitted: bool


@activity.defn
async def finalize_turn_activity(
    input: FinalizeTurnInput,
) -> FinalizeTurnResult | None:
    """Finalize a turn while bridging old workflow and worker versions.

    New workflows ask this activity to commit pointer cleanup and then append
    ``END`` as one retryable operation. Old workflow inputs omit that capability,
    so new workers retain the previous database-only behavior. The optional
    return type lets new workflows recognize an old worker's legacy ``None``
    result and use their temporary stream-emission fallback.
    """
    ctx_role.set(input.role)
    claim_run_id = (
        input.claim_run_id
        if input.claim_run_id is not None
        else (activity.info().workflow_run_id if activity.in_activity() else None)
    )
    await push_updates(input.role, input.channel_updates)
    try:
        async with AgentSessionService.with_session(role=input.role) as service:
            if input.emit_terminal_done:
                await service.finalize_turn(
                    input.session_id,
                    input.run_id,
                    active_stream_id=input.active_stream_id,
                    claim_run_id=claim_run_id,
                )
            else:
                await service.clear_turn_pointers(
                    input.session_id,
                    input.run_id,
                    claim_run_id=claim_run_id,
                )
    except Exception as e:
        logger.warning(
            "Failed to finalize agent turn",
            session_id=str(input.session_id),
            run_id=str(input.run_id),
            error=str(e),
        )
        raise
    if not input.emit_terminal_done:
        # Old workflow code expects this activity to have no result payload.
        return None
    return FinalizeTurnResult(terminal_done_emitted=True)


def get_session_activities() -> list:
    """Get all session-related activities for worker registration."""
    return [
        create_session_activity,
        load_session_activity,
        load_session_messages_activity,
        reconcile_tool_results_activity,
        finalize_turn_activity,
    ]
