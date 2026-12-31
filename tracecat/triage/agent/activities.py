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
from tracecat.triage.agent.eval_arm import EVAL_ARM, FINAL_ANSWER_SCHEMA
from tracecat.triage.agent.prompt import build_system_prompt
from tracecat.triage.agent.runner import (
    TriageRunError,
    TriageRunService,
    narrow_actions,
    narrow_resource_bindings,
    require_triage_tools,
)
from tracecat.triage.agent.schemas import (
    CompleteTriagePassInput,
    FailTriagePassInput,
    FinishTriagePassResult,
    PrepareTriagePassInput,
    PrepareTriagePassResult,
)


@activity.defn
async def prepare_triage_pass_activity(
    input: PrepareTriagePassInput,
) -> PrepareTriagePassResult:
    """Claim the case's triage, create its agent session and prepare the turn.

    The turn runs the workspace's triage preset with the triage system prompt
    in front of the preset's own, the forced tools added and the tools that
    could close the case or change its verdict removed.
    """
    ctx_role.set(input.role)
    try:
        require_triage_tools()
        async with TriageRunService.with_session(role=input.role) as runner:
            triage_pass = await runner.start_pass(input.case_id, input.session_id)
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
                config = replace(
                    preset_config,
                    instructions=build_system_prompt(preset_config.instructions),
                    # Eval-only: every arm ends with the same structured answer.
                    output_type=FINAL_ANSWER_SCHEMA
                    if EVAL_ARM is not None
                    else preset_config.output_type,
                    actions=narrow_actions(preset_config.actions),
                    resource_bindings=narrow_resource_bindings(
                        preset_config.resource_bindings
                    ),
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
    """Rescore the case after its agent turn and mark the pass finished."""
    ctx_role.set(input.role)
    error: str | None = None
    # Read results of a backend that was disabled mid-turn too.
    if (backend := find_agent_backend(input.backend_id)) is None:
        error = "Agent backend is unavailable"
    else:
        error = backend.parse_turn_result(input.output).error
    async with TriageRunService.with_session(role=input.role) as runner:
        triage = await runner.finish_pass(input.case_id, input.session_id, error=error)
    if triage is None:
        return FinishTriagePassResult()
    return FinishTriagePassResult(status=triage.status, error=triage.error)


@activity.defn
async def fail_triage_pass_activity(
    input: FailTriagePassInput,
) -> FinishTriagePassResult:
    """Mark the pass failed, leaving the case's last score as it was."""
    ctx_role.set(input.role)
    async with TriageRunService.with_session(role=input.role) as runner:
        triage = await runner.finish_pass(
            input.case_id,
            input.session_id,
            error=input.error or "Triage run failed",
            prepared=input.prepared,
        )
    if triage is None:
        return FinishTriagePassResult()
    return FinishTriagePassResult(status=triage.status, error=triage.error)
