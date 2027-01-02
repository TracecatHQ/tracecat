"""Services for agentic case triage: settings, hypotheses, tool calls and the verdict."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, selectinload

from tracecat.agent.mcp.plugin_tools import plugin_internal_tools
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope, require_scope
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus, CaseVerdict
from tracecat.cases.schemas import CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    AgentPreset,
    AgentSessionUsage,
    AgentUsageEvent,
    Case,
    CaseEventChange,
    CaseHypothesis,
    CaseHypothesisToolCall,
    CaseTriage,
    CaseTriageSettings,
    CaseTriageToolCall,
    ChangeSet,
    KnowledgeEntry,
    PlatformRegistryIndex,
    PlatformRegistryRepository,
    PlatformRegistryVersion,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseWorkspaceService
from tracecat.triage.agent.context import case_context_signals, load_case_context
from tracecat.triage.answer import ValidatedAnswer
from tracecat.triage.constants import (
    ADD_SUB_CASES_ACTION,
    ESCALATED_VERDICTS,
    MAX_PAST_CASE_INPUT_CHARS,
    MAX_PAST_CASES,
    VERDICT_MALICIOUS,
)
from tracecat.triage.enums import (
    CaseWriteField,
    CaseWriteSkipReason,
    HypothesisKind,
    HypothesisSource,
    HypothesisStatus,
    ToolCallStatus,
    ToolInputSource,
    ToolResultKind,
    TriageClass,
    TriageStatus,
    TriageTrigger,
)
from tracecat.triage.hooks import enqueue_triage, get_settings_row
from tracecat.triage.metrics import analyst_verdicts, human_decisions
from tracecat.triage.mitre import get_mitre_catalog, parent_technique_id
from tracecat.triage.paths import PathError, resolve_path
from tracecat.triage.prompt_template import prompt_template_problems
from tracecat.triage.schemas import (
    AutoCloseRule,
    CaseTriageRead,
    CaseTriageSettingsRead,
    CaseTriageSettingsUpdate,
    CaseWriteRead,
    HypothesisCreate,
    HypothesisCreateRead,
    HypothesisRead,
    HypothesisToolCallRead,
    RecommendedActionRead,
    ToolCallDetailRead,
    ToolCallHighlightRead,
    ToolCallRead,
    ToolInputRead,
    TriageEntityRead,
    TriageUsageRead,
)
from tracecat.triage.tool_calls import (
    INTERNAL_PREFIX,
    USER_MCP_PREFIX,
    ToolInput,
    fallback_input,
    hinted_input,
    is_citable,
    ordered_row,
    ordered_rows,
    result_columns,
    result_preview,
    tool_call_ref,
    tool_identity,
)
from tracecat.triage.types import PastCase, PastEntity, PastHypothesis, PastToolCall
from tracecat.triage.verdicts import (
    VerdictMapping,
    map_verdict,
    needs_review_problems,
    ordered_verdicts,
)

_DONE_STATUSES = (CaseStatus.CLOSED, CaseStatus.RESOLVED)
_UNSET_SEVERITIES = (CaseSeverity.UNKNOWN,)
_UNSET_PRIORITIES = (CasePriority.UNKNOWN,)

type RegistryTitles = Mapping[str, tuple[str | None, str | None]]
"""Registry ``(default_title, display_group)`` by action name."""


def _settings_read(row: CaseTriageSettings | None) -> CaseTriageSettingsRead:
    if row is None:
        return CaseTriageSettingsRead()
    return CaseTriageSettingsRead(
        agent_preset_id=row.agent_preset_id,
        require_payload=row.require_payload,
        retriage_on_payload_change=row.retriage_on_payload_change,
        search_past_cases=row.search_past_cases,
        search_knowledge_enabled=row.search_knowledge_enabled,
        auto_close_rules=[
            AutoCloseRule.model_validate(rule) for rule in row.auto_close_rules
        ],
        prompt_template=row.prompt_template,
        malicious_min_confidence_bps=row.malicious_min_confidence_bps,
        benign_min_confidence_bps=row.benign_min_confidence_bps,
        needs_review_verdicts=[CaseVerdict(v) for v in row.needs_review_verdicts],
    )


def _verdict_mapping(row: CaseTriageSettings | None) -> VerdictMapping:
    if row is None:
        return VerdictMapping()
    return VerdictMapping(
        malicious_min_confidence_bps=row.malicious_min_confidence_bps,
        benign_min_confidence_bps=row.benign_min_confidence_bps,
        needs_review_verdicts=tuple(CaseVerdict(v) for v in row.needs_review_verdicts),
    )


class CaseTriageSettingsService(BaseWorkspaceService):
    """Reads and writes a workspace's case triage settings."""

    service_name = "case_triage_settings"

    @require_scope("workspace:read")
    async def get_settings(self) -> CaseTriageSettingsRead:
        """The workspace's settings; the defaults when none were saved."""
        return _settings_read(await get_settings_row(self.session, self.workspace_id))

    @require_scope("workspace:update")
    async def update_settings(
        self, params: CaseTriageSettingsUpdate
    ) -> CaseTriageSettingsRead:
        """Save the fields set on ``params``, creating the settings row if needed.

        Passing ``agent_preset_id`` as null turns triage off, and
        ``prompt_template`` as null resets the prompt to the default.

        The cut-offs and the needs-review set apply to runs that end after
        the change; verdicts already saved are not rewritten.

        Raises:
            TracecatValidationError: The agent preset is not in this
                workspace, the prompt template is not valid, or the
                needs-review set and the auto-close rules disagree.
        """
        values = params.model_dump(exclude_unset=True, mode="json")
        # Null means "leave unchanged" for every other field.
        values = {
            key: value
            for key, value in values.items()
            if value is not None or key in {"agent_preset_id", "prompt_template"}
        }
        if (template := params.prompt_template) is not None and (
            problems := prompt_template_problems(template)
        ):
            raise TracecatValidationError(
                "Invalid triage prompt template: "
                + "; ".join(problem.message for problem in problems)
            )
        if "needs_review_verdicts" in values or "auto_close_rules" in values:
            # The set and the rules are checked as they will be stored together.
            current = await self.get_settings()
            verdicts = (
                params.needs_review_verdicts
                if params.needs_review_verdicts is not None
                else current.needs_review_verdicts
            )
            rules = (
                params.auto_close_rules
                if params.auto_close_rules is not None
                else current.auto_close_rules
            )
            if problems := needs_review_problems(verdicts, rules):
                raise TracecatValidationError(
                    "Invalid triage settings: " + "; ".join(problems)
                )
            if "needs_review_verdicts" in values:
                values["needs_review_verdicts"] = [
                    verdict.value for verdict in ordered_verdicts(verdicts)
                ]
        if (preset_id := params.agent_preset_id) is not None:
            preset = await self.session.scalar(
                sa.select(AgentPreset.id).where(
                    AgentPreset.id == preset_id,
                    AgentPreset.workspace_id == self.workspace_id,
                )
            )
            if preset is None:
                raise TracecatValidationError(
                    f"Agent preset '{preset_id}' not found in this workspace"
                )
        statement = pg_insert(CaseTriageSettings).values(
            workspace_id=self.workspace_id, **values
        )
        if values:
            statement = statement.on_conflict_do_update(
                constraint="uq_case_triage_settings_workspace",
                set_={**values, "updated_at": sa.func.now()},
            )
        else:
            statement = statement.on_conflict_do_nothing(
                constraint="uq_case_triage_settings_workspace"
            )
        await self.session.execute(statement)
        await self.session.commit()
        row = await get_settings_row(self.session, self.workspace_id)
        if row is not None:
            await self.session.refresh(row)
        return _settings_read(row)


class CaseTriageService(BaseWorkspaceService):
    """A case's triage verdict, its hypotheses and the tool calls behind them."""

    service_name = "case_triage"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.cases = CasesService(session=self.session, role=self.role)

    async def _get_case(self, case_id: uuid.UUID) -> Case:
        case = await self.session.scalar(
            sa.select(Case).where(
                Case.id == case_id, Case.workspace_id == self.workspace_id
            )
        )
        if case is None:
            raise TracecatNotFoundError(f"Case '{case_id}' not found")
        return case

    async def _get_triage_row(self, case_id: uuid.UUID) -> CaseTriage | None:
        return await self.session.scalar(
            sa.select(CaseTriage).where(
                CaseTriage.case_id == case_id,
                CaseTriage.workspace_id == self.workspace_id,
            )
        )

    async def _list_hypothesis_rows(self, case_id: uuid.UUID) -> list[CaseHypothesis]:
        result = await self.session.scalars(
            sa.select(CaseHypothesis)
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
            )
            .order_by(
                CaseHypothesis.position, CaseHypothesis.created_at, CaseHypothesis.id
            )
            .execution_options(populate_existing=True)
        )
        return list(result.all())

    # === Hypotheses ===

    @require_scope("case:update")
    async def create_hypothesis(
        self,
        case_id: uuid.UUID,
        params: HypothesisCreate,
        *,
        created_by: uuid.UUID | None = None,
    ) -> HypothesisCreateRead:
        """Add an analyst's hypothesis to a case and queue a run that answers it.

        The hypothesis stays ``open`` with no tool calls until a triage run
        ends: the run is given every analyst hypothesis of the case and its
        final answer must answer each one.

        Args:
            case_id: The case.
            params: The hypothesis. A sub-technique is stored as its parent.
            created_by: The analyst who wrote it.

        Returns:
            The hypothesis, with ``triage_queued`` saying whether a run was
            queued. None is queued when the caller lacks ``agent:execute``
            or the workspace has no triage agent; the hypothesis then waits
            for the case's next run.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        technique = params.mitre_technique
        hypothesis = CaseHypothesis(
            workspace_id=self.workspace_id,
            case_id=case.id,
            title=params.title,
            statement=params.statement,
            kind=params.kind.value,
            status=HypothesisStatus.OPEN.value,
            source=HypothesisSource.ANALYST.value,
            mitre_tactic=params.mitre_tactic.value if params.mitre_tactic else None,
            mitre_technique=parent_technique_id(technique) if technique else None,
            created_by=created_by,
        )
        self.session.add(hypothesis)
        await self.session.flush()
        # Queueing starts an agent run, so it needs what running an agent
        # needs. Without it the hypothesis is saved for the next run.
        triage_queued = has_scope(
            self.role.scopes or frozenset(), "agent:execute"
        ) and await enqueue_triage(
            self.session, self.role, case.id, TriageTrigger.ANALYST_HYPOTHESIS
        )
        await self.session.commit()
        await self.session.refresh(hypothesis)
        read = _hypothesis_read(hypothesis, {}, cited=())
        return HypothesisCreateRead(**read.model_dump(), triage_queued=triage_queued)

    async def list_analyst_hypotheses(
        self, case_id: uuid.UUID, *, before: datetime | None
    ) -> list[CaseHypothesis]:
        """The case's analyst hypotheses, oldest first.

        A run numbers them in this order, both in its prompt and when its
        answer is checked, so ``before`` (the run's start) keeps a hypothesis
        added mid-run out of both.
        """
        statement = (
            sa.select(CaseHypothesis)
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
                CaseHypothesis.source == HypothesisSource.ANALYST.value,
            )
            .order_by(CaseHypothesis.created_at, CaseHypothesis.id)
            .execution_options(populate_existing=True)
        )
        if before is not None:
            statement = statement.where(CaseHypothesis.created_at <= before)
        return list((await self.session.scalars(statement)).all())

    # === Tool calls ===

    async def list_run_tool_calls(
        self, case_id: uuid.UUID, agent_session_id: uuid.UUID
    ) -> list[CaseTriageToolCall]:
        """Every recorded tool call of one run, in the order they started."""
        result = await self.session.scalars(
            sa.select(CaseTriageToolCall)
            .where(
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.case_id == case_id,
                CaseTriageToolCall.agent_session_id == agent_session_id,
            )
            .order_by(CaseTriageToolCall.seq)
        )
        return list(result.all())

    async def _registry_titles(self, tool_names: Sequence[str]) -> RegistryTitles:
        """Registry titles and display groups of the given actions.

        An organization's own registry wins over the platform's. Names that
        are not registry actions simply find nothing.
        """
        names = sorted(
            {
                name
                for name in tool_names
                if not name.startswith((USER_MCP_PREFIX, INTERNAL_PREFIX))
            }
        )
        if not names:
            return {}
        platform_name = sa.func.concat(
            PlatformRegistryIndex.namespace, ".", PlatformRegistryIndex.name
        )
        platform = (
            sa.select(
                platform_name,
                PlatformRegistryIndex.default_title,
                PlatformRegistryIndex.display_group,
            )
            .join(
                PlatformRegistryVersion,
                PlatformRegistryIndex.registry_version_id == PlatformRegistryVersion.id,
            )
            .join(
                PlatformRegistryRepository,
                PlatformRegistryRepository.current_version_id
                == PlatformRegistryVersion.id,
            )
            .where(platform_name.in_(names))
        )
        titles: dict[str, tuple[str | None, str | None]] = {}
        for name, title, group in (await self.session.execute(platform)).tuples():
            titles[name] = (title, group)
        if (organization_id := self.role.organization_id) is None:
            return titles
        org_name = sa.func.concat(RegistryIndex.namespace, ".", RegistryIndex.name)
        org = (
            sa.select(
                org_name, RegistryIndex.default_title, RegistryIndex.display_group
            )
            .join(
                RegistryVersion, RegistryIndex.registry_version_id == RegistryVersion.id
            )
            .join(
                RegistryRepository,
                RegistryRepository.current_version_id == RegistryVersion.id,
            )
            .where(
                RegistryRepository.organization_id == organization_id,
                org_name.in_(names),
            )
        )
        for name, title, group in (await self.session.execute(org)).tuples():
            titles[name] = (title, group)
        return titles

    async def _cited_tool_call_ids(self, case_id: uuid.UUID) -> set[uuid.UUID]:
        result = await self.session.scalars(
            sa.select(CaseHypothesisToolCall.tool_call_id)
            .join(
                CaseHypothesis,
                CaseHypothesis.id == CaseHypothesisToolCall.hypothesis_id,
            )
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
            )
        )
        return set(result.all())

    @require_scope("case:read")
    async def get_tool_call(
        self, case_id: uuid.UUID, tool_call_id: uuid.UUID
    ) -> ToolCallDetailRead:
        """One tool call of a case's triage with its stored arguments and result.

        Raises:
            TracecatNotFoundError: The case or the tool call does not exist.
        """
        case = await self._get_case(case_id)
        call = await self.session.scalar(
            sa.select(CaseTriageToolCall).where(
                CaseTriageToolCall.id == tool_call_id,
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.case_id == case.id,
            )
        )
        if call is None:
            raise TracecatNotFoundError(f"Tool call '{tool_call_id}' not found")
        titles = await self._registry_titles([call.tool_name])
        cited = call.id in await self._cited_tool_call_ids(case.id)
        read = _tool_call_read(call, titles, cited=cited)
        return ToolCallDetailRead(
            **read.model_dump(),
            arguments=call.arguments,
            result=ordered_rows(call.result, call.result_columns),
        )

    # === Triage state ===

    @require_scope("case:read")
    async def get_triage(self, case_id: uuid.UUID) -> CaseTriageRead | None:
        """A case's triage state with its hypotheses and the latest run's tool calls.

        Returns:
            None when the case has never been queued for triage.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        triage = await self._get_triage_row(case.id)
        if triage is None:
            return None
        return await self._triage_read(triage)

    async def _triage_read(self, triage: CaseTriage) -> CaseTriageRead:
        hypotheses = await self._list_hypothesis_rows(triage.case_id)
        cited_ids = {
            citation.tool_call_id
            for hypothesis in hypotheses
            for citation in hypothesis.tool_calls
        }
        conditions: list[sa.ColumnElement[bool]] = []
        if cited_ids:
            conditions.append(CaseTriageToolCall.id.in_(cited_ids))
        if triage.agent_session_id is not None:
            conditions.append(
                CaseTriageToolCall.agent_session_id == triage.agent_session_id
            )
        calls: list[CaseTriageToolCall] = []
        if conditions:
            result = await self.session.scalars(
                sa.select(CaseTriageToolCall)
                .where(
                    CaseTriageToolCall.workspace_id == self.workspace_id,
                    CaseTriageToolCall.case_id == triage.case_id,
                    sa.or_(*conditions),
                )
                .order_by(CaseTriageToolCall.seq)
            )
            calls = list(result.all())
        titles = await self._registry_titles([call.tool_name for call in calls])
        by_id = {call.id: call for call in calls}
        # A hypothesis names its knowledge entry only to a caller who may read
        # knowledge.
        knowledge_visible = has_scope(self.role.scopes or frozenset(), "knowledge:read")
        knowledge_entry_ids = {
            hypothesis.knowledge_entry_id
            for hypothesis in hypotheses
            if knowledge_visible and hypothesis.knowledge_entry_id is not None
        }
        knowledge_entry_titles: dict[uuid.UUID, str] = {}
        if knowledge_entry_ids:
            entry_rows = await self.session.execute(
                sa.select(KnowledgeEntry.id, KnowledgeEntry.title).where(
                    KnowledgeEntry.workspace_id == self.workspace_id,
                    KnowledgeEntry.id.in_(knowledge_entry_ids),
                )
            )
            knowledge_entry_titles = dict(entry_rows.tuples().all())
        usage = (
            await self._run_usage(triage.agent_session_id)
            if triage.agent_session_id is not None
            else None
        )
        human = human_decisions(self.workspace_id, [triage.case_id])
        decision = (
            (await self.session.execute(sa.select(human.c.user_id, human.c.decided_at)))
            .tuples()
            .one_or_none()
        )
        decided_by, decided_at = decision or (None, None)
        return CaseTriageRead(
            case_id=triage.case_id,
            status=triage.status,
            trigger=triage.trigger,
            run_count=triage.run_count,
            agent_preset_id=triage.agent_preset_id,
            agent_session_id=triage.agent_session_id,
            answer_session_id=triage.answer_session_id,
            triage_verdict=triage.triage_verdict,
            triage_class=triage.triage_class,
            needs_review=triage.needs_review,
            human_decided_by=decided_by,
            human_decided_at=decided_at,
            verdict_mapping=triage.verdict_mapping,
            closed_outside_auto_close=triage.closed_outside_auto_close,
            p_malicious_bps=triage.p_malicious_bps,
            confidence_bps=triage.confidence_bps,
            summary=triage.summary,
            auto_closed=triage.auto_closed,
            case_writes=_case_writes(triage.case_writes),
            reopened=triage.reopened,
            verdict_supported=triage.verdict_supported,
            injection_signals=list(triage.injection_signals),
            answer_stale=(
                triage.answer_session_id is not None
                and triage.answer_session_id != triage.agent_session_id
                and triage.status == TriageStatus.FAILED.value
            ),
            uncited_citable_calls=sum(
                1
                for call in calls
                if call.agent_session_id == triage.answer_session_id
                and call.id not in cited_ids
                and call.status == ToolCallStatus.COMPLETED.value
                and is_citable(call.tool_name)
            ),
            correction_turns=triage.correction_turns,
            answer_rejected=triage.answer_rejected,
            error=triage.error,
            started_at=triage.started_at,
            completed_at=triage.completed_at,
            time_to_verdict_seconds=_time_to_verdict_seconds(triage),
            recommended_actions=[
                RecommendedActionRead.model_validate(action)
                for action in triage.recommended_actions
            ],
            entities=[
                TriageEntityRead.model_validate(entity) for entity in triage.entities
            ],
            usage=usage,
            hypotheses=[
                _hypothesis_read(
                    hypothesis,
                    by_id,
                    cited=cited_ids,
                    titles=titles,
                    knowledge_entry_titles=knowledge_entry_titles,
                    knowledge_visible=knowledge_visible,
                )
                for hypothesis in hypotheses
            ],
            tool_calls=[
                _tool_call_read(call, titles, cited=call.id in cited_ids)
                for call in calls
                if call.agent_session_id == triage.agent_session_id
            ],
        )

    async def _run_usage(self, session_id: uuid.UUID) -> TriageUsageRead | None:
        """Tokens the run's agent session used, from the agent usage ledger."""
        totals = await self.session.scalar(
            sa.select(AgentSessionUsage).where(
                AgentSessionUsage.workspace_id == self.workspace_id,
                AgentSessionUsage.session_id == session_id,
            )
        )
        if totals is None:
            return None
        events = (
            sa.select(AgentUsageEvent.seq, AgentUsageEvent.output_tokens)
            .where(
                AgentUsageEvent.workspace_id == self.workspace_id,
                AgentUsageEvent.session_id == session_id,
            )
            .subquery()
        )
        # The last model call of the run is the one that gave the answer.
        row = (
            await self.session.execute(
                sa.select(
                    sa.func.count(),
                    sa.select(events.c.output_tokens)
                    .order_by(events.c.seq.desc())
                    .limit(1)
                    .scalar_subquery(),
                ).select_from(events)
            )
        ).one()
        llm_calls, final_output_tokens = row.tuple()
        return TriageUsageRead(
            input_tokens=totals.input_tokens,
            cached_input_tokens=totals.cache_read_tokens,
            cache_write_tokens=totals.cache_write_tokens,
            output_tokens=totals.output_tokens,
            final_answer_output_tokens=final_output_tokens,
            llm_calls=llm_calls or None,
            cost_usd=totals.cost_usd,
        )

    # === Past cases ===

    async def past_case_search_enabled(self) -> bool:
        """Whether this workspace lets the agent search its past cases."""
        row = await get_settings_row(self.session, self.workspace_id)
        return True if row is None else row.search_past_cases

    async def knowledge_search_enabled(self) -> bool:
        """Whether this workspace lets the agent search its knowledge entries."""
        row = await get_settings_row(self.session, self.workspace_id)
        return True if row is None else row.search_knowledge_enabled

    @require_scope("case:read")
    async def search_past_cases(
        self,
        *,
        terms: Sequence[str],
        since: datetime | None = None,
        until: datetime | None = None,
        exclude_case_id: uuid.UUID | None = None,
        limit: int = MAX_PAST_CASES,
    ) -> list[PastCase]:
        """Find triaged cases in this workspace that mention any of ``terms``.

        A term is matched, ignoring case, as a substring of an entity of the
        case's answer, the case title,
        description and payload, the triage summary, the hypotheses, their
        result summaries and the arguments of the tool calls of the run that gave the verdict. Cases
        matching more terms come first, then the most recently triaged.
        Results are leads for the agent; they carry no raw tool results.

        Args:
            terms: Entities (users, hosts, IPs, hashes, domains) or keywords.
            since: Only cases triaged at or after this time.
            until: Only cases triaged before this time.
            exclude_case_id: Leave this case out.
            limit: Most cases to return, capped at ``MAX_PAST_CASES``.
        """
        wanted = list(dict.fromkeys(term.strip() for term in terms if term.strip()))
        if not wanted:
            return []
        term_hits = [self._mentions(term) for term in wanted]
        score = sum(
            (sa.case((hit, 1), else_=0) for hit in term_hits), start=sa.literal(0)
        )
        statement = (
            sa.select(Case, CaseTriage, *term_hits)
            .join(CaseTriage, CaseTriage.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                CaseTriage.workspace_id == self.workspace_id,
                CaseTriage.triage_verdict.is_not(None),
                # A run something tried to steer is not a lead worth passing on.
                sa.func.jsonb_array_length(CaseTriage.injection_signals) == 0,
                sa.or_(*term_hits),
            )
            .order_by(
                score.desc(), CaseTriage.completed_at.desc().nulls_last(), Case.id
            )
            .limit(max(1, min(limit, MAX_PAST_CASES)))
        )
        if since is not None:
            statement = statement.where(CaseTriage.completed_at >= since)
        if until is not None:
            statement = statement.where(CaseTriage.completed_at < until)
        if exclude_case_id is not None:
            statement = statement.where(Case.id != exclude_case_id)
        rows = (await self.session.execute(statement)).tuples().all()
        if not rows:
            return []

        case_ids = [row[0].id for row in rows]
        analyst = analyst_verdicts(self.workspace_id, case_ids)
        reviewed = set((await self.session.scalars(sa.select(analyst.c.case_id))).all())
        hypothesis_rows = await self.session.scalars(
            sa.select(CaseHypothesis)
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id.in_(case_ids),
            )
            .options(selectinload(CaseHypothesis.tool_calls))
            .order_by(CaseHypothesis.position, CaseHypothesis.created_at)
        )
        hypotheses: dict[uuid.UUID, list[CaseHypothesis]] = {}
        for hypothesis in hypothesis_rows.all():
            hypotheses.setdefault(hypothesis.case_id, []).append(hypothesis)
        cited_ids = {
            citation.tool_call_id
            for case_hypotheses in hypotheses.values()
            for hypothesis in case_hypotheses
            for citation in hypothesis.tool_calls
        }
        calls: dict[uuid.UUID, tuple[str, dict[str, Any]]] = {}
        if cited_ids:
            # The arguments only: a past case's raw results stay out of reach.
            call_rows = await self.session.execute(
                sa.select(
                    CaseTriageToolCall.id,
                    CaseTriageToolCall.tool_name,
                    CaseTriageToolCall.arguments,
                ).where(
                    CaseTriageToolCall.workspace_id == self.workspace_id,
                    CaseTriageToolCall.id.in_(cited_ids),
                )
            )
            calls = {
                call_id: (tool_name, arguments)
                for call_id, tool_name, arguments in call_rows.tuples().all()
            }

        found: list[PastCase] = []
        for case, triage, *hits in rows:
            triage_verdict = CaseVerdict(triage.triage_verdict)
            analyst_reviewed = case.id in reviewed
            found.append(
                PastCase(
                    case_id=case.id,
                    short_id=case.short_id,
                    title=case.summary,
                    triage_verdict=triage_verdict,
                    triage_class=(
                        TriageClass(triage.triage_class)
                        if triage.triage_class is not None
                        else None
                    ),
                    p_malicious_bps=triage.p_malicious_bps,
                    summary=triage.summary,
                    triaged_at=triage.completed_at,
                    analyst_reviewed=analyst_reviewed,
                    analyst_verdict=case.verdict if analyst_reviewed else None,
                    analyst_overrode_verdict=analyst_reviewed
                    and case.verdict != triage_verdict,
                    entities=tuple(
                        PastEntity(
                            type=str(entity.get("type", "")),
                            value=str(entity.get("value", "")),
                            role=entity.get("role"),
                        )
                        for entity in triage.entities
                    ),
                    matched_terms=tuple(
                        term for term, hit in zip(wanted, hits, strict=True) if hit
                    ),
                    hypotheses=tuple(
                        _past_hypothesis(hypothesis, calls)
                        for hypothesis in hypotheses.get(case.id, [])
                    ),
                )
            )
        return found

    def _mentions(self, term: str) -> sa.ColumnElement[bool]:
        """Whether a triaged case mentions ``term`` anywhere an entity can be."""
        pattern = f"%{_escape_like(term)}%"

        def has(column: QueryableAttribute[Any]) -> sa.ColumnElement[bool]:
            return sa.cast(column, sa.Text).ilike(pattern, escape="\\")

        in_hypothesis = sa.exists().where(
            CaseHypothesis.workspace_id == self.workspace_id,
            CaseHypothesis.case_id == Case.id,
            sa.or_(
                has(CaseHypothesis.title),
                has(CaseHypothesis.statement),
                has(CaseHypothesis.explanation),
            ),
        )
        in_citation = (
            sa.exists()
            .where(
                CaseHypothesisToolCall.hypothesis_id == CaseHypothesis.id,
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == Case.id,
            )
            .where(has(CaseHypothesisToolCall.result_summary))
        )
        in_tool_call = sa.exists().where(
            CaseTriageToolCall.workspace_id == self.workspace_id,
            CaseTriageToolCall.case_id == Case.id,
            CaseTriageToolCall.agent_session_id == CaseTriage.answer_session_id,
            has(CaseTriageToolCall.arguments),
        )
        entity = sa.func.jsonb_array_elements(CaseTriage.entities).table_valued(
            "value", joins_implicitly=True
        )
        in_entity = sa.exists(
            sa.select(sa.literal(1))
            .select_from(entity)
            .where(entity.c.value.op("->>")("value").ilike(pattern, escape="\\"))
        )
        return sa.or_(
            in_entity,
            has(Case.summary),
            has(Case.description),
            has(Case.payload),
            has(CaseTriage.summary),
            in_hypothesis,
            in_citation,
            in_tool_call,
        )

    async def _analyst_holds_verdict(self, case_id: uuid.UUID) -> bool:
        """Whether the case's latest verdict change was a person's direct edit."""
        analyst = analyst_verdicts(self.workspace_id, [case_id])
        return (await self.session.scalar(sa.select(analyst.c.case_id))) is not None

    @require_scope("case:update")
    async def apply_answer(
        self, case_id: uuid.UUID, agent_session_id: uuid.UUID, answer: ValidatedAnswer
    ) -> None:
        """Store a run's validated final answer and write the case verdict.

        The agent's hypotheses replace those of earlier runs; an analyst's
        hypothesis keeps its title and wording and takes the run's status,
        explanation and tool calls. Tool calls of earlier runs are deleted.

        ``case.verdict`` is written through ``CasesService`` as the current
        actor, unless an analyst changed the verdict after triage first gave
        one; then the analyst's verdict stays and the case is not
        auto-closed. A case whose closure requirements are not met is left
        open.

        Raises:
            TracecatNotFoundError: The case or its triage state is gone.
        """
        case = await self.cases.get_case(case_id, for_update=True)
        if case is None:
            raise TracecatNotFoundError(f"Case '{case_id}' not found")
        triage = await self._get_triage_row(case.id)
        if triage is None:
            raise TracecatNotFoundError(f"Case '{case_id}' has no triage state")
        settings = await get_settings_row(self.session, self.workspace_id)
        analyst_holds = (
            triage.triage_verdict is not None
            and await self._analyst_holds_verdict(case.id)
        )

        signals = await self._run_injection_signals(case.id, agent_session_id)
        await self._replace_hypotheses(case.id, agent_session_id, answer)
        await self.session.execute(
            sa.delete(CaseTriageToolCall).where(
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.case_id == case.id,
                CaseTriageToolCall.agent_session_id != agent_session_id,
            )
        )
        mapping = _verdict_mapping(settings)
        triage_class = (
            TriageClass.MALICIOUS
            if answer.verdict == VERDICT_MALICIOUS
            else TriageClass.BENIGN
        )
        verdict = map_verdict(
            triage_class,
            answer.confidence_bps,
            supported=answer.verdict_supported,
            mapping=mapping,
        )
        needs_review = verdict in mapping.needs_review_verdicts
        triage.triage_class = triage_class.value
        triage.triage_verdict = verdict.value
        triage.needs_review = needs_review
        triage.verdict_mapping = {
            "malicious_min_confidence_bps": mapping.malicious_min_confidence_bps,
            "benign_min_confidence_bps": mapping.benign_min_confidence_bps,
            "needs_review_verdicts": [v.value for v in mapping.needs_review_verdicts],
        }
        triage.closed_outside_auto_close = (
            case.status in _DONE_STATUSES
            and not triage.auto_closed
            and await self._closed_in_run(case.id, triage.started_at)
        )
        triage.p_malicious_bps = answer.p_malicious_bps
        triage.confidence_bps = answer.confidence_bps
        triage.summary = answer.summary
        triage.recommended_actions = [
            {"title": action.title, "rationale": action.rationale}
            for action in answer.recommended_actions
        ]
        triage.entities = [
            TriageEntityRead(
                type=entity.type,
                value=entity.value,
                role=entity.role,
                source=entity.source,
                tool_call_id=entity.tool_call_id,
                part=entity.part,
                path=entity.path,
            ).model_dump(mode="json")
            for entity in answer.entities
        ]
        triage.injection_signals = signals
        triage.verdict_supported = answer.verdict_supported
        triage.answer_session_id = agent_session_id
        was_auto_closed = triage.auto_closed
        updates, triage.case_writes = _case_updates(
            case,
            triage.case_writes,
            answer,
            await self._person_edited_fields(case.id),
        )
        if triage.first_verdict_at is None:
            # Verdict changes are compared against this, so use the wall
            # clock like case events do, not the transaction start.
            triage.first_verdict_at = datetime.now(UTC)
        await self.session.flush()

        if not analyst_holds and case.verdict != verdict:
            updates["verdict"] = verdict
        # Triage closed this case as benign and now finds it malicious: the
        # closure no longer stands, so the case goes back to the queue.
        reopen = (
            was_auto_closed
            and not analyst_holds
            and answer.verdict in ESCALATED_VERDICTS
            and case.status in _DONE_STATUSES
        )
        if reopen:
            updates["status"] = CaseStatus.NEW
            triage.auto_closed = False
            triage.reopened = True
        if updates:
            # Commits the answer together with the case changes and their events.
            case = await self.cases.update_case(case, CaseUpdate(**updates))
        else:
            await self.session.commit()

        await self._tag_supported_tactics(case.id, answer)
        rules = settings.auto_close_rules if settings else []
        # A rule closes a case only on an answer a call to an outside system
        # backs, from a run nothing tried to steer.
        if (
            not analyst_holds
            and not reopen
            and answer.verdict_supported
            and not needs_review
            and not signals
            # Closing a parent closes its sub-cases: never the ones this run
            # put there itself, nor one that needs review.
            and not await self._grouped_sub_cases(agent_session_id)
            and not await self._sub_cases_need_review(case.id)
            and case.status not in _DONE_STATUSES
            and _auto_closes(rules, verdict, answer.confidence_bps)
        ):
            await self._auto_close(case)

    async def record_agent_case_writes(
        self, agent_session_id: uuid.UUID, writes: Mapping[CaseWriteField, str]
    ) -> None:
        """Record fields the running agent set on its case with a case tool."""
        triage = await self.session.scalar(
            sa.select(CaseTriage)
            .where(
                CaseTriage.workspace_id == self.workspace_id,
                CaseTriage.agent_session_id == agent_session_id,
                CaseTriage.status == TriageStatus.RUNNING.value,
            )
            .with_for_update()
        )
        if triage is None:
            return
        record = dict(triage.case_writes)
        for name, value in writes.items():
            record[name.value] = {"value": value, "written": value, "skipped": False}
        triage.case_writes = record
        await self.session.commit()

    async def _person_edited_fields(self, case_id: uuid.UUID) -> set[CaseWriteField]:
        """The case fields triage writes whose latest change a person made directly."""
        latest = (
            sa.select(CaseEventChange.field_key, CaseEventChange.change_set_id)
            .where(
                CaseEventChange.workspace_id == self.workspace_id,
                CaseEventChange.case_id == case_id,
                CaseEventChange.field_key.in_([f.value for f in CaseWriteField]),
            )
            .distinct(CaseEventChange.field_key)
            .order_by(
                CaseEventChange.field_key,
                CaseEventChange.created_at.desc(),
                CaseEventChange.id.desc(),
            )
            .subquery("latest_field_line")
        )
        keys = await self.session.scalars(
            sa.select(latest.c.field_key)
            .join(ChangeSet, ChangeSet.id == latest.c.change_set_id)
            .where(
                ChangeSet.actor_type == ChangeActorType.USER,
                ChangeSet.via.is_(None),
            )
        )
        return {CaseWriteField(key) for key in keys.all()}

    async def _closed_in_run(
        self, case_id: uuid.UUID, started_at: datetime | None
    ) -> bool:
        """Whether the case was closed or resolved since the run started, by
        anything but a person directly.

        A triage run's case tools cannot close a case, but a user MCP tool
        or a workflow the agent runs can.
        """
        if started_at is None:
            return False
        closed = await self.session.scalar(
            sa.select(CaseEventChange.id)
            .outerjoin(ChangeSet, ChangeSet.id == CaseEventChange.change_set_id)
            .where(
                CaseEventChange.workspace_id == self.workspace_id,
                CaseEventChange.case_id == case_id,
                CaseEventChange.field_key == "status",
                CaseEventChange.created_at >= started_at,
                CaseEventChange.new_value.in_(
                    [sa.cast(sa.literal(f'"{s.value}"'), JSONB) for s in _DONE_STATUSES]
                ),
                sa.not_(
                    sa.and_(
                        ChangeSet.actor_type == ChangeActorType.USER,
                        ChangeSet.via.is_(None),
                    )
                ),
            )
            .limit(1)
        )
        return closed is not None

    async def _grouped_sub_cases(self, agent_session_id: uuid.UUID) -> bool:
        """Whether the run put cases under a parent with a case tool."""
        return bool(
            await self.session.scalar(
                sa.select(
                    sa.exists().where(
                        CaseTriageToolCall.workspace_id == self.workspace_id,
                        CaseTriageToolCall.agent_session_id == agent_session_id,
                        CaseTriageToolCall.tool_name == ADD_SUB_CASES_ACTION,
                    )
                )
            )
        )

    async def _sub_cases_need_review(self, case_id: uuid.UUID) -> bool:
        """Whether an open sub-case of the case is waiting for an analyst."""
        return bool(
            await self.session.scalar(
                sa.select(
                    sa.exists().where(
                        Case.workspace_id == self.workspace_id,
                        Case.parent_id == case_id,
                        Case.status.notin_(_DONE_STATUSES),
                        CaseTriage.case_id == Case.id,
                        CaseTriage.workspace_id == self.workspace_id,
                        CaseTriage.needs_review.is_(True),
                    )
                )
            )
        )

    async def _run_injection_signals(
        self, case_id: uuid.UUID, agent_session_id: uuid.UUID
    ) -> list[str]:
        """Prompt-injection patterns in the case context or a result of the run."""
        context = await load_case_context(self.cases, case_id)
        found = set(case_context_signals(context))
        rows = await self.session.scalars(
            sa.select(CaseTriageToolCall.injection_signals).where(
                CaseTriageToolCall.workspace_id == self.workspace_id,
                CaseTriageToolCall.case_id == case_id,
                CaseTriageToolCall.agent_session_id == agent_session_id,
                sa.func.jsonb_array_length(CaseTriageToolCall.injection_signals) > 0,
            )
        )
        for row in rows.all():
            found.update(row)
        return sorted(found)

    async def _replace_hypotheses(
        self, case_id: uuid.UUID, agent_session_id: uuid.UUID, answer: ValidatedAnswer
    ) -> None:
        await self.session.execute(
            sa.delete(CaseHypothesis).where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
                CaseHypothesis.source == HypothesisSource.AGENT.value,
            )
        )
        analyst_ids = [
            hypothesis.analyst_hypothesis_id
            for hypothesis in answer.hypotheses
            if hypothesis.analyst_hypothesis_id is not None
        ]
        analyst_rows: dict[uuid.UUID, CaseHypothesis] = {}
        if analyst_ids:
            await self.session.execute(
                sa.delete(CaseHypothesisToolCall).where(
                    CaseHypothesisToolCall.workspace_id == self.workspace_id,
                    CaseHypothesisToolCall.hypothesis_id.in_(analyst_ids),
                )
            )
            result = await self.session.scalars(
                sa.select(CaseHypothesis)
                .where(
                    CaseHypothesis.workspace_id == self.workspace_id,
                    CaseHypothesis.case_id == case_id,
                    CaseHypothesis.id.in_(analyst_ids),
                )
                .execution_options(populate_existing=True)
            )
            analyst_rows = {row.id: row for row in result.all()}
        for position, hypothesis in enumerate(answer.hypotheses):
            row: CaseHypothesis | None = None
            if (analyst_id := hypothesis.analyst_hypothesis_id) is not None:
                row = analyst_rows.get(analyst_id)
                if row is None:
                    # Deleted while the run was in flight; nothing to answer.
                    continue
            if row is None:
                row = CaseHypothesis(
                    workspace_id=self.workspace_id,
                    case_id=case_id,
                    title=hypothesis.title,
                    kind=hypothesis.kind.value,
                    source=HypothesisSource.AGENT.value,
                    mitre_tactic=(
                        hypothesis.mitre_tactic.value
                        if hypothesis.mitre_tactic
                        else None
                    ),
                    mitre_technique=hypothesis.mitre_technique,
                    knowledge_entry_id=hypothesis.knowledge_entry_id,
                )
                self.session.add(row)
            row.agent_session_id = agent_session_id
            row.position = position
            row.status = hypothesis.status.value
            row.explanation = hypothesis.explanation
            await self.session.flush()
            self.session.add_all(
                CaseHypothesisToolCall(
                    workspace_id=self.workspace_id,
                    hypothesis_id=row.id,
                    tool_call_id=citation.tool_call_id,
                    position=index,
                    stance=citation.stance.value,
                    input_path=citation.input_path,
                    input_label=citation.input_label,
                    result_summary=citation.result_summary,
                    question=citation.question,
                    highlights=list(citation.highlights),
                )
                for index, citation in enumerate(hypothesis.tool_calls)
            )

    async def _tag_supported_tactics(
        self, case_id: uuid.UUID, answer: ValidatedAnswer
    ) -> None:
        """Tag the case with the MITRE tactic of every supported malicious hypothesis."""
        tactics = {
            hypothesis.mitre_tactic
            for hypothesis in answer.hypotheses
            if hypothesis.mitre_tactic is not None
            and hypothesis.kind is HypothesisKind.MALICIOUS
            and hypothesis.status is HypothesisStatus.SUPPORTED
        }
        if not tactics:
            return
        names = {key: info.name for key, info in get_mitre_catalog().tactics.items()}
        for tactic in sorted(tactics):
            await self.cases.tags.add_case_tag(
                case_id, names.get(tactic, tactic.value), create_if_missing=True
            )

    async def _auto_close(self, case: Case) -> None:
        case_id = case.id
        try:
            await self.cases.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
        except TracecatValidationError as e:
            self.logger.info(
                "Case not auto-closed: closure requirements not met",
                case_id=str(case_id),
                error=str(e),
            )
            return
        await self.session.execute(
            sa.update(CaseTriage)
            .where(
                CaseTriage.case_id == case_id,
                CaseTriage.workspace_id == self.workspace_id,
            )
            .values(auto_closed=True)
        )
        await self.session.commit()

    @require_scope("case:update")
    async def enqueue(self, case_id: uuid.UUID, trigger: TriageTrigger) -> bool:
        """Mark a case's triage pending and start its run.

        Returns:
            False, having done nothing, when the workspace has no triage agent
            preset.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        queued = await enqueue_triage(self.session, self.role, case.id, trigger)
        await self.session.commit()
        return queued


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _past_hypothesis(
    hypothesis: CaseHypothesis,
    calls: Mapping[uuid.UUID, tuple[str, Mapping[str, Any]]],
) -> PastHypothesis:
    cited: list[PastToolCall] = []
    for citation in hypothesis.tool_calls:
        if (call := calls.get(citation.tool_call_id)) is None:
            continue
        tool_name, arguments = call
        shown = hinted_input(
            tool_name, arguments, citation.input_path, citation.input_label
        ) or fallback_input(tool_name, arguments)
        cited.append(
            PastToolCall(
                tool_name=tool_name,
                stance=citation.stance,
                input_label=shown.label if shown else None,
                input_value=shown.value[:MAX_PAST_CASE_INPUT_CHARS] if shown else None,
                result_summary=citation.result_summary,
            )
        )
    return PastHypothesis(
        title=hypothesis.title,
        kind=hypothesis.kind,
        status=hypothesis.status,
        explanation=hypothesis.explanation,
        mitre_tactic=hypothesis.mitre_tactic,
        mitre_technique=hypothesis.mitre_technique,
        tool_calls=tuple(cited),
    )


def _case_updates(
    case: Case,
    written: Mapping[str, Any],
    answer: ValidatedAnswer,
    person_edited: Collection[CaseWriteField],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Case fields the answer fills in, and the new record of triage's writes.

    A field is written when it is still unset or still holds what triage
    last wrote there. Any other value is left alone and recorded as skipped,
    with whether a person last set it (``person_edited``) or it was already
    set some other way. The updates are keyed by ``CaseUpdate`` field name,
    whose value types differ per field.
    """
    updates: dict[str, Any] = {}
    record = dict(written)
    proposals: list[tuple[CaseWriteField, Any, str | None, bool]] = [
        (
            CaseWriteField.DESCRIPTION,
            answer.description or None,
            case.description or None,
            not case.description,
        ),
        (
            CaseWriteField.SEVERITY,
            answer.severity,
            case.severity.value,
            case.severity in _UNSET_SEVERITIES,
        ),
        (
            CaseWriteField.PRIORITY,
            answer.priority,
            case.priority.value,
            case.priority in _UNSET_PRIORITIES,
        ),
    ]
    for field, proposed, current, unset in proposals:
        if proposed is None:
            continue
        value = str(proposed.value) if isinstance(proposed, Enum) else str(proposed)
        last = _last_written(record.get(field))
        if current == value:
            # Nothing to write. An unchanged description stays triage's own.
            owned = value if field is CaseWriteField.DESCRIPTION else last
            record[field] = {"value": value, "written": owned, "skipped": False}
        elif unset or current == last:
            updates[field] = proposed
            record[field] = {"value": value, "written": value, "skipped": False}
        else:
            reason = (
                CaseWriteSkipReason.PERSON_EDIT
                if field in person_edited
                else CaseWriteSkipReason.ALREADY_SET
            )
            record[field] = {
                "value": value,
                "written": last,
                "skipped": True,
                "reason": reason.value,
            }
    return updates, record


def person_held_fields(case: Case, written: Mapping[str, Any]) -> set[CaseWriteField]:
    """Fields of a case a person set: not unset, and not what triage last wrote."""
    current: dict[CaseWriteField, tuple[str | None, bool]] = {
        CaseWriteField.DESCRIPTION: (case.description or None, not case.description),
        CaseWriteField.SEVERITY: (
            case.severity.value,
            case.severity in _UNSET_SEVERITIES,
        ),
        CaseWriteField.PRIORITY: (
            case.priority.value,
            case.priority in _UNSET_PRIORITIES,
        ),
    }
    return {
        name
        for name, (value, unset) in current.items()
        if not unset and value != _last_written(written.get(name))
    }


def _last_written(entry: object) -> str | None:
    """The value triage last wrote to a field, from its stored record."""
    match entry:
        case {"written": str(value)}:
            return value
    return None


def _case_writes(record: Mapping[str, Any]) -> list[CaseWriteRead]:
    writes: list[CaseWriteRead] = []
    for field in CaseWriteField:
        match record.get(field):
            case {"value": str(value), "skipped": bool(skipped)} as entry:
                reason: CaseWriteSkipReason | None = None
                if skipped:
                    # A record from before reasons were kept cannot say a
                    # person made the edit.
                    reason = CaseWriteSkipReason(
                        entry.get("reason", CaseWriteSkipReason.ALREADY_SET.value)
                    )
                writes.append(
                    CaseWriteRead(
                        field=field,
                        value=value,
                        skipped_person_edit=(reason is CaseWriteSkipReason.PERSON_EDIT),
                        skipped_reason=reason,
                    )
                )
    return writes


def _auto_closes(
    rules: Sequence[dict[str, object]], verdict: CaseVerdict, confidence_bps: int
) -> bool:
    for raw in rules:
        rule = AutoCloseRule.model_validate(raw)
        if rule.verdict == verdict and confidence_bps >= rule.min_confidence_bps:
            return True
    return False


def _time_to_verdict_seconds(triage: CaseTriage) -> int | None:
    start, end = triage.first_started_at, triage.first_verdict_at
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds())


def _input_read(
    tool_input: ToolInput | None, source: ToolInputSource
) -> ToolInputRead | None:
    if tool_input is None:
        return None
    return ToolInputRead(
        path=tool_input.path,
        label=tool_input.label,
        value=tool_input.value,
        truncated=tool_input.truncated,
        source=source,
    )


def _internal_titles() -> dict[str, str]:
    return {name: tool.title for name, tool in plugin_internal_tools().items()}


def _tool_call_read(
    call: CaseTriageToolCall, titles: RegistryTitles, *, cited: bool
) -> ToolCallRead:
    identity = tool_identity(
        call.tool_name, titles=titles, internal_titles=_internal_titles()
    )
    status = ToolCallStatus(call.status)
    kind = ToolResultKind(call.result_kind)
    return ToolCallRead(
        id=call.id,
        agent_session_id=call.agent_session_id,
        seq=call.seq,
        ref=tool_call_ref(call.seq),
        tool_name=call.tool_name,
        tool_kind=identity.kind,
        display_name=identity.display_name,
        integration=identity.integration,
        status=status,
        error=call.error,
        started_at=call.started_at,
        completed_at=call.completed_at,
        duration_ms=call.duration_ms,
        subagent_type=call.subagent_type if call.subagent_id else None,
        parent_ref=tool_call_ref(call.parent_seq) if call.parent_seq else None,
        input=_input_read(
            fallback_input(call.tool_name, call.arguments), ToolInputSource.FALLBACK
        ),
        arguments_truncated=call.arguments_truncated,
        result_kind=kind,
        result_preview=result_preview(
            status, kind, call.result, call.result_size, call.error
        ),
        result_size=call.result_size,
        result_columns=list(call.result_columns) or result_columns(kind, call.result),
        result_truncated=call.result_truncated,
        cited=cited,
        citable=is_citable(call.tool_name),
    )


def _citation_read(
    citation: CaseHypothesisToolCall, call: CaseTriageToolCall, titles: RegistryTitles
) -> HypothesisToolCallRead:
    read = _tool_call_read(call, titles, cited=True)
    hinted = hinted_input(
        call.tool_name, call.arguments, citation.input_path, citation.input_label
    )
    highlights: list[ToolCallHighlightRead] = []
    for path in citation.highlights:
        try:
            value = resolve_path(call.result, path)
        except PathError:
            continue
        if isinstance(value, Mapping):
            # A highlighted row, in the tool's column order.
            value = ordered_row(value, call.result_columns)
        highlights.append(ToolCallHighlightRead(path=path, value=value))
    return HypothesisToolCallRead(
        tool_call=read,
        stance=citation.stance,
        question=citation.question,
        input=_input_read(hinted, ToolInputSource.MODEL) or read.input,
        result_summary=citation.result_summary or read.result_preview or "",
        highlights=highlights,
    )


def _hypothesis_read(
    hypothesis: CaseHypothesis,
    calls: Mapping[uuid.UUID, CaseTriageToolCall],
    *,
    cited: Sequence[uuid.UUID] | set[uuid.UUID],
    titles: RegistryTitles | None = None,
    knowledge_entry_titles: Mapping[uuid.UUID, str] | None = None,
    knowledge_visible: bool = True,
) -> HypothesisRead:
    citations = hypothesis.tool_calls if cited else []
    knowledge_entry_title = (
        knowledge_entry_titles.get(hypothesis.knowledge_entry_id)
        if hypothesis.knowledge_entry_id is not None
        and knowledge_entry_titles is not None
        else None
    )
    return HypothesisRead(
        id=hypothesis.id,
        case_id=hypothesis.case_id,
        agent_session_id=hypothesis.agent_session_id,
        position=hypothesis.position,
        title=hypothesis.title,
        statement=hypothesis.statement,
        explanation=hypothesis.explanation,
        kind=hypothesis.kind,
        status=hypothesis.status,
        source=hypothesis.source,
        mitre_tactic=hypothesis.mitre_tactic,
        mitre_technique=hypothesis.mitre_technique,
        knowledge_entry_id=(
            hypothesis.knowledge_entry_id if knowledge_visible else None
        ),
        knowledge_entry_title=knowledge_entry_title,
        created_by=hypothesis.created_by,
        created_at=hypothesis.created_at,
        updated_at=hypothesis.updated_at,
        tool_calls=[
            _citation_read(citation, calls[citation.tool_call_id], titles or {})
            for citation in citations
            if citation.tool_call_id in calls
        ],
    )
