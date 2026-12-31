"""Starts and finishes one pass of a case's triage run.

A pass is one run of the workspace's triage agent on the case, in its own
agent session. ``case_triage`` tracks it: pending -> running -> completed or
failed. Each pass ends by rescoring the case from whatever was recorded.
"""

from __future__ import annotations

import uuid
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
from tracecat.db.models import CaseTriage
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseWorkspaceService
from tracecat.triage.agent.context import load_case_context
from tracecat.triage.agent.eval_arm import EVAL_ARM, EvalArm
from tracecat.triage.agent.prompt import build_triage_prompt
from tracecat.triage.agent.tools import DUCKDB_ACTION, TRIAGE_TOOL_NAMES
from tracecat.triage.enums import TriageStatus, TriageTrigger
from tracecat.triage.hooks import get_settings_row
from tracecat.triage.mitre import get_mitre_catalog
from tracecat.triage.schemas import CaseTriageRead
from tracecat.triage.service import CaseTriageService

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
status or severity, or trigger automatic sub-case closure. The run writes the
description and custom fields through its own ``update_case`` tool instead."""


class TriageRunError(TracecatValidationError):
    """The triage run cannot start, and retrying will not help."""


@dataclass(frozen=True, slots=True)
class TriagePass:
    """A claimed pass, ready for its agent turn."""

    session_id: uuid.UUID
    preset_id: uuid.UUID
    preset_version_id: uuid.UUID
    prompt: str


def narrow_actions(actions: list[str] | None) -> list[str]:
    """The run's registry actions: the preset's, minus denied, plus forced."""
    if EVAL_ARM is EvalArm.PLAIN:
        # Eval-only: the SQL tool needs its action; nothing else is granted.
        return [DUCKDB_ACTION]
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
            await self.session.commit()

        triage_service = CaseTriageService(self.session, self.role)
        context = await load_case_context(triage_service.cases, case_id)
        return TriagePass(
            session_id=session_id,
            preset_id=preset_id,
            preset_version_id=preset_version_id,
            prompt=build_triage_prompt(context, trigger),
        )

    async def finish_pass(
        self,
        case_id: uuid.UUID,
        session_id: uuid.UUID,
        *,
        error: str | None,
        prepared: bool = True,
    ) -> CaseTriage | None:
        """Rescore the case and mark the pass completed or failed.

        A completed pass is rescored from what was recorded, credited to the
        agent session. A failed pass is not rescored: the case keeps the last
        score the engine wrote, or none when it was never scored, so a run
        that broke before gathering evidence does not read as a verdict. A
        triage that was queued again while the pass ran stays pending for the
        next pass.

        Args:
            case_id: The case.
            session_id: The pass's agent session.
            error: Why the pass failed; None when it completed.
            prepared: False when the pass failed before it claimed the triage
                row, so there is no session of its own to credit.
        """
        triage = await self._locked_triage(case_id)
        if triage is None:
            return None
        owns_row = triage.agent_session_id == session_id
        actor_session_id = triage.agent_session_id
        await self.session.commit()

        if error is None and actor_session_id is not None:
            # Without a session the rescore would be credited to the person who
            # triggered the run and read as an analyst override.
            token = ctx_agent_session_id.set(actor_session_id)
            try:
                scored = await CaseTriageService(self.session, self.role).recompute(
                    case_id
                )
                await self._tag_counted_tactics(case_id, scored)
            except Exception as e:
                await self.session.rollback()
                self.logger.warning(
                    "Failed to rescore case after triage pass",
                    case_id=str(case_id),
                    error_type=type(e).__name__,
                )
                error = error or f"Scoring failed: {type(e).__name__}"
            finally:
                ctx_agent_session_id.reset(token)

        triage = await self._locked_triage(case_id)
        if triage is None:
            return None
        running = triage.status == TriageStatus.RUNNING.value
        unclaimed = not prepared and triage.status == TriageStatus.PENDING.value
        if (running and owns_row) or unclaimed:
            triage.status = (
                TriageStatus.FAILED.value if error else TriageStatus.COMPLETED.value
            )
            triage.error = error[:MAX_STORED_ERROR_LENGTH] if error else None
            triage.completed_at = datetime.now(UTC)
        await self.session.commit()
        await self.session.refresh(triage)
        return triage

    async def _tag_counted_tactics(
        self, case_id: uuid.UUID, scored: CaseTriageRead
    ) -> None:
        """Tag the case with the MITRE tactic of every hypothesis a counted fact supports."""
        tactics = {
            hypothesis.mitre_tactic
            for hypothesis in scored.hypotheses
            if hypothesis.mitre_tactic is not None
            and any(evidence_row.counted for evidence_row in hypothesis.evidence)
        }
        if not tactics:
            return
        names = {key: info.name for key, info in get_mitre_catalog().tactics.items()}
        tags = CaseTriageService(self.session, self.role).cases.tags
        for tactic in sorted(tactics):
            await tags.add_case_tag(
                case_id, names.get(tactic, tactic.value), create_if_missing=True
            )
