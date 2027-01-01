"""Temporal activities of the case triage run."""

from __future__ import annotations

from dataclasses import replace

from temporalio import activity
from temporalio.exceptions import ApplicationError

from tracecat.agent.backends.registry import find_agent_backend
from tracecat.agent.backends.turns import build_child_agent_turn
from tracecat.agent.error_policy import (
    agent_default_model_unavailable,
    agent_provider_credentials_missing,
)
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.service import AgentSessionService
from tracecat.contexts import ctx_role
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    EntitlementRequired,
    PresetDefaultModelUnavailableError,
    TracecatNotFoundError,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.temporal.errors import raise_application_error_from_classification
from tracecat.triage.agent.capture import RECORD_BUILTIN_CALL_TOOL
from tracecat.triage.agent.prompt import build_system_prompt
from tracecat.triage.agent.runner import (
    TriageRunError,
    TriageRunService,
    narrow_actions,
    require_triage_tools,
)
from tracecat.triage.agent.schemas import (
    CompleteTriagePassInput,
    FailTriagePassInput,
    FinishTriagePassResult,
    PrepareTriagePassInput,
    PrepareTriagePassResult,
)
from tracecat.triage.agent.tools import SUBAGENT_TRIAGE_TOOLS
from tracecat.triage.answer import FINAL_ANSWER_SCHEMA
from tracecat.triage.constants import (
    CASE_WRITE_ACTIONS,
    CORRECTION_TOOL_REFUSAL,
    SUBAGENT_READ_ACTIONS,
)


@activity.defn
async def prepare_triage_pass_activity(
    input: PrepareTriagePassInput,
) -> PrepareTriagePassResult:
    """Claim the case's triage, create its agent session and prepare the turn.

    The turn runs the workspace's triage preset with the triage system prompt
    in front of the preset's own, the forced tools added, the tools that
    could close the case or change its verdict removed, and the structured
    final answer as its output. With ``problems`` it prepares the correction
    turn on the pass's existing session instead.
    """
    ctx_role.set(input.role)
    try:
        require_triage_tools()
        async with TriageRunService.with_session(role=input.role) as runner:
            if input.problems is None:
                triage_pass = await runner.start_pass(input.case_id, input.session_id)
            else:
                triage_pass = await runner.correction_prompt(
                    input.case_id, input.session_id, input.problems
                )
            if triage_pass is None:
                return PrepareTriagePassResult()
            session_service = AgentSessionService(runner.session, input.role)
            agents = AgentManagementService(
                runner.session, session_service.execution_role
            )
            async with agents.with_preset_config(
                preset_id=triage_pass.preset_id,
                preset_version_id=triage_pass.preset_version_id,
            ) as preset_config:
                correcting = input.problems is not None
                config = replace(
                    preset_config,
                    instructions=build_system_prompt(preset_config.instructions),
                    # Every run ends with the same forced structured answer.
                    output_type=FINAL_ANSWER_SCHEMA,
                    actions=narrow_actions(preset_config.actions),
                    # The correction turn only rewrites the answer. Its tools
                    # stay listed, so the cached prefix still matches.
                    refuse_tool_calls=CORRECTION_TOOL_REFUSAL if correcting else None,
                    builtin_tool_recorder=RECORD_BUILTIN_CALL_TOOL,
                    # Subagents investigate with the read-only triage tools
                    # and never edit a case.
                    subagent_internal_tools=list(SUBAGENT_TRIAGE_TOOLS),
                    subagent_actions=list(SUBAGENT_READ_ACTIONS),
                    subagent_denied_actions=list(CASE_WRITE_ACTIONS),
                )
                prepared_turn = await session_service.prepare_new_turn(
                    triage_pass.session_id, triage_pass.prompt, config=config
                )
                turn = await build_child_agent_turn(
                    prepared_turn,
                    role=session_service.execution_role,
                    config=config,
                    tools=narrow_actions(prepared_turn.tools),
                    environment=DEFAULT_SECRETS_ENVIRONMENT,
                )
    except (EntitlementRequired, TriageRunError, TracecatNotFoundError) as e:
        # Retrying cannot help until the workspace is reconfigured.
        raise ApplicationError(
            str(e), type=e.__class__.__name__, non_retryable=True
        ) from e
    except AgentProviderCredentialsNotFoundError as e:
        raise_application_error_from_classification(
            agent_provider_credentials_missing(e)
        )
    except PresetDefaultModelUnavailableError as e:
        raise_application_error_from_classification(agent_default_model_unavailable(e))
    return PrepareTriagePassResult(turn=turn)


@activity.defn
async def complete_triage_pass_activity(
    input: CompleteTriagePassInput,
) -> FinishTriagePassResult:
    """Validate and store the turn's final answer and mark the pass finished.

    An invalid answer fails the pass, or, while ``correctable``, leaves it
    running and returns the problems for one correction turn.
    """
    ctx_role.set(input.role)
    error: str | None = None
    output: object = None
    # Read results of a backend that was disabled mid-turn too.
    if (backend := find_agent_backend(input.backend_id)) is None:
        error = "Agent backend is unavailable"
    else:
        result = backend.parse_turn_result(input.output)
        error, output = result.error, result.output
    async with TriageRunService.with_session(role=input.role) as runner:
        outcome = await runner.finish_pass(
            input.case_id,
            input.session_id,
            error=error,
            output=output,
            correctable=input.correctable,
        )
    if outcome is None:
        return FinishTriagePassResult()
    return FinishTriagePassResult(
        status=outcome.status, error=outcome.error, problems=list(outcome.problems)
    )


@activity.defn
async def fail_triage_pass_activity(
    input: FailTriagePassInput,
) -> FinishTriagePassResult:
    """Mark the pass failed, leaving the case's last verdict as it was."""
    ctx_role.set(input.role)
    async with TriageRunService.with_session(role=input.role) as runner:
        outcome = await runner.finish_pass(
            input.case_id,
            input.session_id,
            error=input.error or "Triage run failed",
            prepared=input.prepared,
        )
    if outcome is None:
        return FinishTriagePassResult()
    return FinishTriagePassResult(status=outcome.status, error=outcome.error)
