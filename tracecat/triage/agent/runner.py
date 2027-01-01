"""Starts and finishes one pass of a case's triage run.

A pass is one run of the workspace's triage agent on the case, in its own
agent session. ``case_triage`` tracks it: pending -> running -> completed or
failed. A pass completes only when its final answer passes validation; the
verdict and hypotheses of the case come from that answer.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa

from tracecat.agent.mcp.plugin_tools import plugin_internal_tools
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.session.schemas import AgentSessionCreate
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.cases.agent_sessions.service import (
    CaseAgentSessionInteractionService,
)
from tracecat.cases.enums import CaseAgentSessionInteractionOperation
from tracecat.contexts import ctx_agent_session_id
from tracecat.db.models import (
    Case,
    CaseHypothesisToolCall,
    CaseTriage,
    CaseTriageSettings,
    CaseTriageToolCall,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseWorkspaceService
from tracecat.triage.agent.context import load_case_context
from tracecat.triage.agent.prompt import (
    build_correction_prompt,
    build_triage_prompt,
)
from tracecat.triage.agent.tools import DUCKDB_ACTION, TRIAGE_TOOL_NAMES
from tracecat.triage.answer import (
    AnswerError,
    StoredToolCall,
    ValidatedAnswer,
    validate_answer,
)
from tracecat.triage.enums import (
    ToolCallStatus,
    ToolResultKind,
    TriageStatus,
    TriageTrigger,
)
from tracecat.triage.hooks import get_settings_row
from tracecat.triage.service import CaseTriageService
from tracecat.triage.tool_calls import is_builtin_tool, is_citable

TRIAGE_SESSION_CONTEXT = {"session_origin": "case_triage"}
MAX_STORED_ERROR_LENGTH = 2_000

FORCED_ACTIONS: tuple[str, ...] = (
    DUCKDB_ACTION,
    "core.cases.add_case_tag",
    "core.cases.link_row",
    "core.cases.get_linked_case_rows",
)
"""Registry actions every triage run has, whatever the preset allows."""

DENIED_ACTIONS: frozenset[str] = frozenset(
    {
        "core.cases.update_case",
        "core.cases.delete_case",
        "core.cases.add_sub_cases",
        "core.cases.remove_sub_cases",
    }
)
"""Actions stripped from the run: they can close the case, change its verdict,
status or severity, or trigger automatic sub-case closure. The run's verdict,
and the description, severity and priority it proposes, reach the case only
through its validated final answer."""


class TriageRunError(TracecatValidationError):
    """The triage run cannot start, and retrying will not help."""


@dataclass(frozen=True, slots=True)
class PassOutcome:
    """How finishing a pass went."""

    status: str
    """The triage status after the call."""
    error: str | None = None
    problems: Sequence[str] = ()
    """Why the final answer was rejected, when the pass may still correct it."""


@dataclass(frozen=True, slots=True)
class TriagePass:
    """A claimed pass, ready for its agent turn."""

    session_id: uuid.UUID
    preset_id: uuid.UUID
    preset_version_id: uuid.UUID
    prompt: str


def narrow_actions(actions: list[str] | None) -> list[str]:
    """The run's registry actions: the preset's, minus denied, plus forced."""
    kept = [action for action in actions or [] if action not in DENIED_ACTIONS]
    return list(dict.fromkeys([*kept, *FORCED_ACTIONS]))


def narrow_resource_bindings(
    bindings: list[ResourceBinding] | None,
) -> list[ResourceBinding] | None:
    """Make case bindings read-only: a writable case tool could close a case."""
    if bindings is None:
        return None
    return [
        binding.model_copy(update={"access": ResourceAccess.READ})
        if binding.kind is ResourceKind.CASE
        else binding
        for binding in bindings
    ]


def require_triage_tools() -> None:
    """Fail the run when the triage tools are not installed in this process.

    Raises:
        TriageRunError: The ``tracecat.agent_internal_tools`` entry point of
            the triage tools is missing.
    """
    installed = plugin_internal_tools()
    if missing := [name for name in TRIAGE_TOOL_NAMES if name not in installed]:
        raise TriageRunError(
            "Case triage tools are not installed; reinstall the tracecat package "
            f"to register them (missing: {', '.join(missing)})"
        )


class TriageRunService(BaseWorkspaceService):
    """Claims a case's triage for a pass and records how the pass ended."""

    service_name = "case_triage_run"

    async def _locked_triage(self, case_id: uuid.UUID) -> CaseTriage | None:
        return await self.session.scalar(
            sa.select(CaseTriage)
            .where(
                CaseTriage.case_id == case_id,
                CaseTriage.workspace_id == self.workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def start_pass(
        self, case_id: uuid.UUID, session_id: uuid.UUID
    ) -> TriagePass | None:
        """Mark the case's triage running and create the pass's agent session.

        Safe to retry: a pass already claimed for ``session_id`` is reused.

        Returns:
            None when the case has no triage row (it was deleted).

        Raises:
            TriageRunError: The workspace has no triage agent selected.
        """
        triage = await self._locked_triage(case_id)
        if triage is None:
            return None
        settings = await get_settings_row(self.session, self.workspace_id)
        if settings is None or (preset_id := settings.agent_preset_id) is None:
            raise TriageRunError("No triage agent is selected for this workspace")

        session_service = AgentSessionService(self.session, self.role)
        trigger = TriageTrigger(triage.trigger)
        claimed = (
            triage.status == TriageStatus.RUNNING.value
            and triage.agent_session_id == session_id
        )
        if claimed:
            agent_session = await session_service.get_session(session_id)
            if agent_session is None:
                raise TracecatNotFoundError("Triage agent session not found")
            if agent_session.agent_preset_version_id is None:
                raise TracecatNotFoundError("Triage agent session has no preset")
            preset_version_id = agent_session.agent_preset_version_id
        else:
            preset_version = await AgentPresetService(
                self.session, session_service.execution_role
            ).resolve_agent_preset_version(preset_id=preset_id)
            preset_version_id = preset_version.id
            triage.status = TriageStatus.RUNNING.value
            triage.agent_preset_id = preset_id
            triage.agent_session_id = session_id
            triage.run_count += 1
            triage.started_at = datetime.now(UTC)
            if triage.first_started_at is None:
                triage.first_started_at = triage.started_at
            triage.completed_at = None
            triage.error = None
            triage.correction_turns = 0
            triage.answer_rejected = False
            # Hold the flush until create_session adds the row that
            # agent_session_id references; its commit persists both together.
            with self.session.no_autoflush:
                await session_service.create_session(
                    AgentSessionCreate(
                        id=session_id,
                        title="Case triage",
                        entity_type=AgentSessionEntity.CASE,
                        entity_id=case_id,
                        agent_preset_id=preset_id,
                        agent_preset_version_id=preset_version_id,
                    ),
                    channel_context=TRIAGE_SESSION_CONTEXT,
                )
            await CaseAgentSessionInteractionService(self.session, self.role).record(
                case_id=case_id,
                agent_session_id=session_id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )
            await self._drop_stale_tool_calls(case_id, session_id)
            await self.session.commit()

        triage_service = CaseTriageService(self.session, self.role)
        context = await load_case_context(triage_service.cases, case_id)
        analyst_hypotheses = await triage_service.list_analyst_hypotheses(
            case_id, before=triage.started_at
        )
        return TriagePass(
            session_id=session_id,
            preset_id=preset_id,
            preset_version_id=preset_version_id,
            prompt=build_triage_prompt(
                context,
                trigger,
                analyst_hypotheses,
                template=await self.session.scalar(
                    sa.select(CaseTriageSettings.prompt_template).where(
                        CaseTriageSettings.workspace_id == self.workspace_id
                    )
                ),
            ),
        )

    async def _drop_stale_tool_calls(
        self, case_id: uuid.UUID, session_id: uuid.UUID
    ) -> None:
        """Delete tool calls of earlier runs that no hypothesis cites.

        Calls a hypothesis cites stay until a later run's answer replaces
        that hypothesis, so a failed run never strips the evidence shown.
        """
        cited = sa.select(CaseHypothesisToolCall.tool_call_id).where(
            CaseHypothesisToolCall.workspace_id == self.workspace_id
        )
        await self.session.execute(
            sa.delete(CaseTriageToolCall).where(
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.case_id == case_id,
                CaseTriageToolCall.agent_session_id != session_id,
                CaseTriageToolCall.id.not_in(cited),
            )
        )

    async def correction_prompt(
        self, case_id: uuid.UUID, session_id: uuid.UUID, problems: Sequence[str]
    ) -> TriagePass | None:
        """The follow-up turn that asks the run to correct a rejected answer.

        Returns:
            None when the pass no longer owns the case's triage.
        """
        triage = await self._locked_triage(case_id)
        await self.session.commit()
        if (
            triage is None
            or triage.agent_session_id != session_id
            or triage.status != TriageStatus.RUNNING.value
        ):
            return None
        agent_session = await AgentSessionService(self.session, self.role).get_session(
            session_id
        )
        if (
            agent_session is None
            or agent_session.agent_preset_id is None
            or agent_session.agent_preset_version_id is None
        ):
            raise TracecatNotFoundError("Triage agent session not found")
        calls = await CaseTriageService(self.session, self.role).list_run_tool_calls(
            case_id, session_id
        )
        return TriagePass(
            session_id=session_id,
            preset_id=agent_session.agent_preset_id,
            preset_version_id=agent_session.agent_preset_version_id,
            prompt=build_correction_prompt(problems, calls),
        )

    async def _count_correction(
        self, case_id: uuid.UUID, session_id: uuid.UUID
    ) -> None:
        await self.session.execute(
            sa.update(CaseTriage)
            .where(
                CaseTriage.workspace_id == self.workspace_id,
                CaseTriage.case_id == case_id,
                CaseTriage.agent_session_id == session_id,
            )
            .values(correction_turns=CaseTriage.correction_turns + 1)
        )
        await self.session.commit()

    async def _validated_answer(
        self,
        triage: CaseTriage,
        session_id: uuid.UUID,
        output: object,
        *,
        correctable: bool,
    ) -> ValidatedAnswer:
        """Check the turn's output against the run's recorded tool calls.

        Raises:
            AnswerError: The output is not a valid final answer.
        """
        service = CaseTriageService(self.session, self.role)
        calls = await service.list_run_tool_calls(triage.case_id, session_id)
        analyst_hypotheses = await service.list_analyst_hypotheses(
            triage.case_id, before=triage.started_at
        )
        return validate_answer(
            output,
            tool_calls={
                call.seq: StoredToolCall(
                    id=call.id,
                    seq=call.seq,
                    arguments=call.arguments,
                    result=call.result,
                    citable=is_citable(call.tool_name),
                    status=ToolCallStatus(call.status),
                    result_kind=ToolResultKind(call.result_kind),
                    fetched=not is_builtin_tool(call.tool_name),
                )
                for call in calls
            },
            analyst_hypotheses={
                number: hypothesis.id
                for number, hypothesis in enumerate(analyst_hypotheses, start=1)
            },
            payload=await self.session.scalar(
                sa.select(Case.payload).where(
                    Case.workspace_id == self.workspace_id,
                    Case.id == triage.case_id,
                )
            ),
            # Only the first turn can be sent back, so only it may reject a
            # display pointer; the correction turn drops one still wrong.
            lenient=not correctable,
        )

    async def finish_pass(
        self,
        case_id: uuid.UUID,
        session_id: uuid.UUID,
        *,
        error: str | None,
        output: object = None,
        correctable: bool = False,
        prepared: bool = True,
    ) -> PassOutcome | None:
        """Validate the run's final answer, store it and mark the pass finished.

        A pass completes only with a valid final answer: the verdict,
        confidence and hypotheses all come from it, credited to the agent
        session. Anything else fails the pass and writes no verdict, so the
        case keeps the verdict of its last valid answer, or none. A triage
        that was queued again while the pass ran stays pending for the next
        pass.

        Args:
            case_id: The case.
            session_id: The pass's agent session.
            error: Why the pass failed; None when its turn returned.
            output: The turn's output, when it returned.
            correctable: Whether an invalid answer may be sent back once.
                When it is, the pass stays running and the outcome carries
                the problems instead of failing.
            prepared: False when the pass failed before it claimed the triage
                row, so there is no session of its own to credit.

        Returns:
            None when the case's triage row is gone.
        """
        triage = await self._locked_triage(case_id)
        if triage is None:
            return None
        owns_row = triage.agent_session_id == session_id
        answer_rejected = False
        await self.session.commit()

        if error is None and owns_row:
            try:
                answer = await self._validated_answer(
                    triage, session_id, output, correctable=correctable
                )
            except AnswerError as e:
                if correctable:
                    await self._count_correction(case_id, session_id)
                    return PassOutcome(status=triage.status, problems=e.problems)
                error = f"Final answer rejected: {e}"
                answer_rejected = True
            else:
                # Without a session the verdict would be credited to the person
                # who triggered the run and read as an analyst override.
                token = ctx_agent_session_id.set(session_id)
                try:
                    await CaseTriageService(self.session, self.role).apply_answer(
                        case_id, session_id, answer
                    )
                except Exception as e:
                    await self.session.rollback()
                    self.logger.warning(
                        "Failed to store the triage answer",
                        case_id=str(case_id),
                        error_type=type(e).__name__,
                    )
                    error = f"Storing the final answer failed: {type(e).__name__}"
                finally:
                    ctx_agent_session_id.reset(token)

        triage = await self._locked_triage(case_id)
        if triage is None:
            return None
        if owns_row:
            # A call still running when the turn ended never returned.
            await self.session.execute(
                sa.update(CaseTriageToolCall)
                .where(
                    CaseTriageToolCall.workspace_id == self.workspace_id,
                    CaseTriageToolCall.agent_session_id == session_id,
                    CaseTriageToolCall.status == ToolCallStatus.RUNNING.value,
                )
                .values(
                    status=ToolCallStatus.FAILED.value,
                    error="The run ended before this call returned",
                )
            )
        running = triage.status == TriageStatus.RUNNING.value
        unclaimed = not prepared and triage.status == TriageStatus.PENDING.value
        if (running and owns_row) or unclaimed:
            triage.status = (
                TriageStatus.FAILED.value if error else TriageStatus.COMPLETED.value
            )
            triage.error = error[:MAX_STORED_ERROR_LENGTH] if error else None
            triage.answer_rejected = answer_rejected
            triage.completed_at = datetime.now(UTC)
        await self.session.commit()
        await self.session.refresh(triage)
        return PassOutcome(status=triage.status, error=triage.error)
