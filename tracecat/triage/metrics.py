"""Funnel and evaluation metrics for agentic case triage.

An override is a ``verdict_changed`` case event that a person made directly
(not an agent, and not via a workflow or MCP) after triage first gave
its verdict (``case_triage.first_verdict_at``) and that is still the case's
latest verdict change. The final verdict is
the current ``case.verdict``; malicious (``TRUE_POSITIVE``) is the positive
class.

Accuracy, precision, recall, escalation and the Brier score compare the
agent's own pick (``case_triage.triage_class``: malicious or benign) with the
final verdict. The case verdict triage saved (``triage_verdict``) depends on
the workspace's cut-offs, so it is only counted: confirmed, needs review and
closed benign. Changing a cut-off therefore never changes an accuracy figure.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from tracecat.authz.controls import require_scope
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.cases.search_service import parse_case_short_id
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    Case,
    CaseEvent,
    CaseEventChange,
    CaseHypothesis,
    CaseTriage,
    CaseTriageToolCall,
    ChangeSet,
)
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.triage.constants import (
    BPS_SCALE,
    FINAL_BENIGN_VERDICTS,
    FINAL_MALICIOUS_VERDICTS,
    TRIAGE_EVAL_ERROR_MAX_CHARS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
)
from tracecat.triage.enums import TriageClass, TriageEvalOutcome, TriageStatus
from tracecat.triage.schemas import (
    TriageEvalBucket,
    TriageEvalMetricsRead,
    TriageEvalPage,
    TriageEvalRowRead,
    TriageEvalTotals,
    TriageFunnelRead,
)
from tracecat.triage.types import TriageEvalFilters

_VERDICT_FIELD_KEY = "verdict"
_DONE_STATUSES = (CaseStatus.CLOSED, CaseStatus.RESOLVED)
_STATUS_FIELD_KEY = "status"
_PICKS = (TriageClass.BENIGN.value, TriageClass.MALICIOUS.value)


def human_decisions(
    workspace_id: uuid.UUID, case_ids: Sequence[uuid.UUID] | None = None
) -> sa.Subquery:
    """Who first decided each triaged case after triage's verdict, and when.

    One row per such case: ``case_id``, ``user_id`` and ``decided_at``, the
    earliest time a person directly changed the verdict, or closed or resolved
    the case. Changes made through a workflow or an MCP client, by an agent,
    or by an auto-close rule do not count.

    Args:
        workspace_id: The workspace.
        case_ids: Only look at these cases.
    """
    closing = [sa.cast(sa.literal(f'"{s.value}"'), JSONB) for s in _DONE_STATUSES]
    decisions = (
        sa.select(
            CaseEventChange.case_id,
            ChangeSet.actor_id.label("user_id"),
            CaseEventChange.created_at.label("decided_at"),
        )
        .join(ChangeSet, ChangeSet.id == CaseEventChange.change_set_id)
        .join(CaseTriage, CaseTriage.case_id == CaseEventChange.case_id)
        .where(
            CaseEventChange.workspace_id == workspace_id,
            CaseEventChange.created_at > CaseTriage.first_verdict_at,
            ChangeSet.actor_type == ChangeActorType.USER,
            ChangeSet.via.is_(None),
            sa.or_(
                CaseEventChange.field_key == _VERDICT_FIELD_KEY,
                sa.and_(
                    CaseEventChange.field_key == _STATUS_FIELD_KEY,
                    CaseEventChange.new_value.in_(closing),
                ),
            ),
        )
        .distinct(CaseEventChange.case_id)
        .order_by(
            CaseEventChange.case_id,
            CaseEventChange.created_at,
            CaseEventChange.id,
        )
    )
    if case_ids is not None:
        decisions = decisions.where(CaseEventChange.case_id.in_(case_ids))
    return decisions.subquery("human_decision")


def _time_to_human_verdict_seconds(
    human: sa.Subquery,
) -> sa.ColumnElement[Any]:
    return sa.func.extract("epoch", human.c.decided_at - CaseTriage.first_verdict_at)


def analyst_verdicts(
    workspace_id: uuid.UUID, case_ids: Sequence[uuid.UUID] | None = None
) -> sa.Subquery:
    """Cases whose latest verdict change was made by a person directly.

    One row per such case: ``case_id``, ``user_id`` and ``changed_at``.

    Args:
        workspace_id: The workspace.
        case_ids: Only look at these cases.
    """
    latest_stmt = (
        sa.select(
            CaseEventChange.case_id,
            CaseEventChange.event_id,
            CaseEventChange.change_set_id,
            CaseEventChange.created_at,
        )
        .where(
            CaseEventChange.workspace_id == workspace_id,
            CaseEventChange.field_key == _VERDICT_FIELD_KEY,
        )
        .distinct(CaseEventChange.case_id)
        .order_by(
            CaseEventChange.case_id,
            CaseEventChange.created_at.desc(),
            CaseEventChange.id.desc(),
        )
    )
    if case_ids is not None:
        latest_stmt = latest_stmt.where(CaseEventChange.case_id.in_(case_ids))
    latest = latest_stmt.subquery("latest_verdict_line")
    return (
        sa.select(
            latest.c.case_id,
            ChangeSet.actor_id.label("user_id"),
            latest.c.created_at.label("changed_at"),
        )
        .join(ChangeSet, ChangeSet.id == latest.c.change_set_id)
        .join(CaseEvent, CaseEvent.id == latest.c.event_id)
        .join(CaseTriage, CaseTriage.case_id == latest.c.case_id)
        .where(
            # A verdict set before triage first gave a verdict is the
            # triage's to replace. Null (no verdict yet) compares as no match.
            latest.c.created_at > CaseTriage.first_verdict_at,
            ChangeSet.actor_type == ChangeActorType.USER,
            ChangeSet.via.is_(None),
            CaseEvent.type == CaseEventType.VERDICT_CHANGED,
        )
        .subquery("analyst_verdict")
    )


def ratio_bps(numerator: int, denominator: int) -> int | None:
    """``numerator / denominator`` in basis points, or None when undefined."""
    if denominator <= 0:
        return None
    return (numerator * BPS_SCALE + denominator // 2) // denominator


def _count(condition: sa.ColumnElement[bool]) -> sa.ColumnElement[int]:
    return sa.func.count().filter(condition)


def _final_verdict() -> sa.ColumnElement[str]:
    """``case.verdict`` as stored on ``case_triage``: the enum value, not its name."""
    return sa.func.lower(sa.cast(Case.verdict, sa.String))


def _created_between(
    start: datetime | None, end: datetime | None
) -> list[sa.ColumnElement[bool]]:
    conditions: list[sa.ColumnElement[bool]] = []
    if start is not None:
        conditions.append(Case.created_at >= start)
    if end is not None:
        conditions.append(Case.created_at < end)
    return conditions


def _time_to_verdict_seconds() -> sa.ColumnElement[float | None]:
    """Seconds from the start of the first agent run to the first verdict.

    Null when either time is missing or the verdict came before the run.
    """
    seconds = sa.func.extract(
        "epoch", CaseTriage.first_verdict_at - CaseTriage.first_started_at
    )
    return sa.case((seconds >= 0, seconds), else_=None)


def _overridden(analyst: sa.Subquery) -> sa.ColumnElement[bool]:
    return analyst.c.case_id.is_not(None)


def _reviewed(analyst: sa.Subquery) -> sa.ColumnElement[bool]:
    """An analyst overrode the verdict, or closed the case triage left open."""
    return sa.or_(
        _overridden(analyst),
        sa.and_(Case.status.in_(_DONE_STATUSES), CaseTriage.auto_closed.is_(False)),
    )


def _correct(analyst: sa.Subquery) -> sa.ColumnElement[bool]:
    """Reviewed, and the final verdict is the one the agent's pick stands for."""
    return sa.and_(
        _reviewed(analyst),
        sa.or_(
            sa.and_(
                CaseTriage.triage_class == TriageClass.MALICIOUS.value,
                Case.verdict == VERDICT_MALICIOUS,
            ),
            sa.and_(
                CaseTriage.triage_class == TriageClass.BENIGN.value,
                Case.verdict == VERDICT_BENIGN,
            ),
        ),
    )


def _disagrees() -> sa.ColumnElement[bool]:
    """The final verdict's class is the opposite of the agent's pick.

    ``true_positive`` and ``suspicious`` are malicious; ``benign`` and
    ``false_positive`` are benign. ``unknown``, ``disregard``, ``test`` and
    no verdict have no class, so they disagree with neither pick.
    """
    return sa.or_(
        sa.and_(
            CaseTriage.triage_class == TriageClass.MALICIOUS.value,
            Case.verdict.in_(FINAL_BENIGN_VERDICTS),
        ),
        sa.and_(
            CaseTriage.triage_class == TriageClass.BENIGN.value,
            Case.verdict.in_(FINAL_MALICIOUS_VERDICTS),
        ),
    )


def _outcome_condition(
    outcome: TriageEvalOutcome, analyst: sa.Subquery
) -> sa.ColumnElement[bool]:
    match outcome:
        case TriageEvalOutcome.CORRECT:
            return _correct(analyst)
        case TriageEvalOutcome.INCORRECT:
            return sa.and_(_reviewed(analyst), sa.not_(_correct(analyst)))
        case TriageEvalOutcome.OVERRIDDEN:
            return _overridden(analyst)
        case TriageEvalOutcome.NOT_REVIEWED:
            return sa.not_(_reviewed(analyst))


def _search_condition(search: str) -> sa.ColumnElement[bool] | None:
    """Match the case title, or the case number when the term is a short ID."""
    if not (term := search.strip()):
        return None
    conditions: list[sa.ColumnElement[bool]] = [
        Case.summary.icontains(term, autoescape=True)
    ]
    if (number := parse_case_short_id(term)) is not None:
        conditions.append(Case.case_number == number)
    return sa.or_(*conditions)


def _filter_conditions(
    filters: TriageEvalFilters, analyst: sa.Subquery
) -> list[sa.ColumnElement[bool]]:
    conditions: list[sa.ColumnElement[bool]] = []
    if filters.search and (search := _search_condition(filters.search)) is not None:
        conditions.append(search)
    if filters.triage_verdict:
        conditions.append(
            CaseTriage.triage_verdict.in_([v.value for v in filters.triage_verdict])
        )
    if filters.final_verdict:
        conditions.append(Case.verdict.in_(filters.final_verdict))
    if filters.outcome:
        conditions.append(
            sa.or_(*(_outcome_condition(o, analyst) for o in filters.outcome))
        )
    if filters.severity:
        conditions.append(Case.severity.in_(filters.severity))
    if filters.status:
        conditions.append(CaseTriage.status.in_([s.value for s in filters.status]))
    if filters.auto_closed is not None:
        conditions.append(CaseTriage.auto_closed.is_(filters.auto_closed))
    if filters.needs_review is not None:
        conditions.append(CaseTriage.needs_review.is_(filters.needs_review))
    return conditions


def _eval_columns(
    analyst: sa.Subquery, human: sa.Subquery
) -> list[sa.ColumnElement[Any]]:
    """The aggregates behind ``TriageEvalTotals``, over cases with a triage verdict."""
    overridden = _overridden(analyst)
    reviewed = _reviewed(analyst)
    decided = CaseTriage.triage_class.in_(_PICKS)
    triage_positive = CaseTriage.triage_class == TriageClass.MALICIOUS.value
    final_positive = Case.verdict == VERDICT_MALICIOUS
    final_benign = Case.verdict == VERDICT_BENIGN
    escalated = sa.and_(reviewed, triage_positive)
    needs_review = CaseTriage.needs_review.is_(True)
    human_seconds = _time_to_human_verdict_seconds(human)
    median_human = sa.func.percentile_cont(0.5).within_group(human_seconds)
    return [
        _count(CaseTriage.triage_verdict == VERDICT_MALICIOUS.value).label("confirmed"),
        _count(needs_review).label("needs_review"),
        _count(sa.and_(needs_review, reviewed, final_positive)).label(
            "needs_review_malicious"
        ),
        _count(sa.and_(needs_review, reviewed, final_benign)).label(
            "needs_review_benign"
        ),
        _count(
            sa.and_(
                CaseTriage.triage_verdict == VERDICT_BENIGN.value,
                Case.status.in_(_DONE_STATUSES),
            )
        ).label("closed_benign"),
        median_human.label("median_human"),
        median_human.filter(needs_review).label("median_human_needs_review"),
        median_human.filter(sa.not_(needs_review)).label("median_human_other"),
        sa.func.count().label("triaged"),
        _count(reviewed).label("reviewed"),
        _count(overridden).label("overridden"),
        _count(_correct(analyst)).label("correct"),
        _count(sa.and_(reviewed, triage_positive)).label("triage_positive"),
        _count(sa.and_(reviewed, final_positive)).label("final_positive"),
        _count(sa.and_(reviewed, triage_positive, final_positive)).label(
            "true_positive"
        ),
        _count(sa.and_(reviewed, final_benign)).label("final_benign"),
        _count(escalated).label("escalated"),
        _count(sa.and_(escalated, final_positive)).label("escalated_malicious"),
        _count(sa.and_(escalated, final_benign)).label("escalated_benign"),
        _count(CaseTriage.auto_closed.is_(True)).label("auto_closed"),
        _count(decided).label("agent_verdict"),
        _count(sa.and_(decided, overridden)).label("agent_verdict_changed"),
        _count(sa.and_(decided, overridden, _disagrees())).label(
            "agent_verdict_overridden"
        ),
        sa.func.avg(CaseTriage.confidence_bps).filter(decided).label("mean_confidence"),
        sa.func.percentile_cont(0.5)
        .within_group(_time_to_verdict_seconds())
        .label("median_time_to_verdict"),
        # Mean squared error of the stated probability against the analyst's
        # final label, over reviewed cases that ended malicious or benign.
        sa.func.avg(
            sa.func.power(
                sa.cast(CaseTriage.p_malicious_bps, sa.Float) / BPS_SCALE
                - sa.case((final_positive, 1.0), else_=0.0),
                2,
            )
        )
        .filter(
            sa.and_(
                reviewed,
                sa.or_(final_positive, final_benign),
                CaseTriage.p_malicious_bps.is_not(None),
            )
        )
        .label("brier"),
    ]


def _eval_totals(row: sa.Row[Any]) -> TriageEvalTotals:
    return TriageEvalTotals(
        triaged=row.triaged,
        reviewed=row.reviewed,
        overridden=row.overridden,
        agent_verdict=row.agent_verdict,
        agent_verdict_upheld=row.agent_verdict - row.agent_verdict_overridden,
        agent_verdict_overridden=row.agent_verdict_overridden,
        agent_verdict_changed=row.agent_verdict_changed,
        no_agent_verdict=row.triaged - row.agent_verdict,
        accuracy_bps=ratio_bps(row.correct, row.reviewed),
        precision_bps=ratio_bps(row.true_positive, row.triage_positive),
        recall_bps=ratio_bps(row.true_positive, row.final_positive),
        escalated=row.escalated,
        escalated_malicious=row.escalated_malicious,
        escalated_benign=row.escalated_benign,
        escalation_recall_bps=ratio_bps(row.escalated_malicious, row.final_positive),
        escalation_precision_bps=ratio_bps(row.escalated_malicious, row.escalated),
        escalated_benign_bps=ratio_bps(row.escalated_benign, row.final_benign),
        override_rate_bps=ratio_bps(row.overridden, row.triaged),
        auto_close_rate_bps=ratio_bps(row.auto_closed, row.triaged),
        mean_confidence_bps=(
            None if row.mean_confidence is None else round(row.mean_confidence)
        ),
        agent_verdict_rate_bps=ratio_bps(row.agent_verdict, row.triaged),
        agent_verdict_override_rate_bps=ratio_bps(
            row.agent_verdict_overridden, row.agent_verdict
        ),
        brier_score_bps=(None if row.brier is None else round(row.brier * BPS_SCALE)),
        median_time_to_verdict_seconds=_rounded(row.median_time_to_verdict),
        confirmed=row.confirmed,
        needs_review=row.needs_review,
        needs_review_rate_bps=ratio_bps(row.needs_review, row.triaged),
        needs_review_malicious=row.needs_review_malicious,
        needs_review_benign=row.needs_review_benign,
        closed_benign=row.closed_benign,
        median_time_to_human_verdict_seconds=_rounded(row.median_human),
        median_time_to_human_verdict_needs_review_seconds=_rounded(
            row.median_human_needs_review
        ),
        median_time_to_human_verdict_other_seconds=_rounded(row.median_human_other),
    )


def _rounded(value: float | None) -> int | None:
    return None if value is None else round(value)


class TriageMetricsService(BaseWorkspaceService):
    """Reads the triage funnel and the agent-versus-analyst evaluation."""

    service_name = "case_triage_metrics"

    @require_scope("case:read")
    async def get_funnel(
        self, *, start: datetime | None = None, end: datetime | None = None
    ) -> TriageFunnelRead:
        """Count the cases created in ``[start, end)`` at each funnel stage.

        Every stage is a subset of the one before it.

        - ``cases``: every case created in the range, triaged or not.
        - ``triaged``: triage gave the case a verdict.
        - ``verdict_by_agent``: the agent's malicious-or-benign pick is on record.
        - ``auto_closed``: an auto-close rule then closed the case.
        - ``verdict_upheld``: no analyst has changed that verdict since.

        ``needs_review`` counts the triaged cases whose saved verdict needed
        review; it is beside the funnel, not a step of it.
        """
        analyst = analyst_verdicts(self.workspace_id)
        triaged = CaseTriage.triage_verdict.is_not(None)
        decided = sa.and_(triaged, CaseTriage.triage_class.in_(_PICKS))
        auto_closed = sa.and_(decided, CaseTriage.auto_closed.is_(True))
        upheld = sa.and_(auto_closed, analyst.c.case_id.is_(None))
        statement = (
            sa.select(
                sa.func.count().label("cases"),
                _count(triaged).label("triaged"),
                _count(decided).label("verdict_by_agent"),
                _count(sa.and_(triaged, CaseTriage.needs_review.is_(True))).label(
                    "needs_review"
                ),
                _count(auto_closed).label("auto_closed"),
                _count(upheld).label("verdict_upheld"),
            )
            .select_from(Case)
            .outerjoin(CaseTriage, CaseTriage.case_id == Case.id)
            .outerjoin(analyst, analyst.c.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                *_created_between(start, end),
            )
        )
        row = (await self.session.execute(statement)).one()
        return TriageFunnelRead(
            cases=row.cases,
            triaged=row.triaged,
            verdict_by_agent=row.verdict_by_agent,
            needs_review=row.needs_review,
            auto_closed=row.auto_closed,
            verdict_upheld=row.verdict_upheld,
        )

    def _eval_statement(
        self,
        *columns: sa.ColumnElement[Any],
        start: datetime | None,
        end: datetime | None,
    ) -> sa.Select[Any]:
        analyst = analyst_verdicts(self.workspace_id)
        human = human_decisions(self.workspace_id)
        return (
            sa.select(*columns, *_eval_columns(analyst, human))
            .select_from(Case)
            .join(CaseTriage, CaseTriage.case_id == Case.id)
            .outerjoin(analyst, analyst.c.case_id == Case.id)
            .outerjoin(human, human.c.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                CaseTriage.triage_verdict.is_not(None),
                *_created_between(start, end),
            )
        )

    @require_scope("case:read")
    async def get_eval_metrics(
        self, *, start: datetime | None = None, end: datetime | None = None
    ) -> TriageEvalMetricsRead:
        """Compare the triage verdict against the final verdict of reviewed cases.

        A case is reviewed once an analyst overrode the triage verdict, or
        closed or resolved the case without changing it. Cases triage
        closed itself are not reviewed until someone overrides them.

        Returns the totals of the cases created in ``[start, end)``, the
        totals of the range of equal length before it, and the totals of
        each UTC day in the range that has a triaged case.
        """
        current = (
            await self.session.execute(self._eval_statement(start=start, end=end))
        ).one()
        previous: TriageEvalTotals | None = None
        if start is not None:
            length = (end or datetime.now(UTC)) - start
            previous_row = (
                await self.session.execute(
                    self._eval_statement(start=start - length, end=start)
                )
            ).one()
            previous = _eval_totals(previous_row)
        day = sa.cast(sa.func.timezone("UTC", Case.created_at), sa.Date).label("day")
        buckets = await self.session.execute(
            self._eval_statement(day, start=start, end=end).group_by(day).order_by(day)
        )
        return TriageEvalMetricsRead(
            **_eval_totals(current).model_dump(),
            previous=previous,
            series=[
                TriageEvalBucket(day=row.day, **_eval_totals(row).model_dump())
                for row in buckets
            ],
        )

    @require_scope("case:read")
    async def list_eval_rows(
        self,
        page: PageParams,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        filters: TriageEvalFilters | None = None,
    ) -> TriageEvalPage:
        """A page of triaged cases, newest first, each with its triage and final verdict.

        Lists triaged cases and cases whose run failed before a verdict; the
        metrics count only the triaged ones. ``total`` counts every listed case
        matching the range and the filters.

        Raises:
            PaginationError: The cursor is not valid for this list.
        """
        analyst = analyst_verdicts(self.workspace_id)
        human = human_decisions(self.workspace_id)
        hypothesis = aliased(CaseHypothesis)
        tool_call = aliased(CaseTriageToolCall)
        hypothesis_count = (
            sa.select(sa.func.count())
            .where(hypothesis.case_id == Case.id)
            .correlate(Case)
            .scalar_subquery()
        )
        tool_call_count = (
            sa.select(sa.func.count())
            .where(
                tool_call.case_id == Case.id,
                tool_call.agent_session_id == CaseTriage.agent_session_id,
            )
            .correlate(Case, CaseTriage)
            .scalar_subquery()
        )
        statement = (
            sa.select(
                Case,
                CaseTriage,
                analyst.c.user_id,
                analyst.c.changed_at,
                hypothesis_count,
                tool_call_count,
                human.c.user_id,
                human.c.decided_at,
            )
            .join(CaseTriage, CaseTriage.case_id == Case.id)
            .outerjoin(analyst, analyst.c.case_id == Case.id)
            .outerjoin(human, human.c.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                sa.or_(
                    CaseTriage.triage_verdict.is_not(None),
                    CaseTriage.status == TriageStatus.FAILED.value,
                ),
                *_created_between(start, end),
                *_filter_conditions(filters or TriageEvalFilters(), analyst),
            )
        )
        total = await self.session.scalar(
            sa.select(sa.func.count()).select_from(
                statement.with_only_columns(Case.id).subquery()
            )
        )
        rows = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(Case.created_at.desc(), Case.id.desc()),
            row_factory=_eval_row,
        )
        return TriageEvalPage(
            items=rows.items,
            next_cursor=rows.next_cursor,
            prev_cursor=rows.prev_cursor,
            total=total or 0,
        )


def _eval_row(row: tuple[object, ...]) -> TriageEvalRowRead:
    (
        case,
        triage,
        user_id,
        changed_at,
        hypothesis_count,
        tool_call_count,
        decided_by,
        decided_at,
    ) = row
    if decided_at is not None and not isinstance(decided_at, datetime):
        raise TypeError("Unexpected triage eval row")
    if not isinstance(case, Case) or not isinstance(triage, CaseTriage):
        raise TypeError("Unexpected triage eval row")
    return TriageEvalRowRead.model_validate(
        {
            "case_id": case.id,
            "case_short_id": case.short_id,
            "case_summary": case.summary,
            "severity": case.severity,
            "case_status": case.status,
            "triage_status": triage.status,
            "triage_error": _eval_error(triage),
            "triage_verdict": triage.triage_verdict,
            "triage_class": triage.triage_class,
            "needs_review": triage.needs_review,
            "time_to_human_verdict_seconds": _seconds_between(
                triage.first_verdict_at, decided_at
            ),
            "human_decided_by": decided_by,
            "human_decided_at": decided_at,
            "p_malicious_bps": triage.p_malicious_bps,
            "confidence_bps": triage.confidence_bps,
            "final_verdict": case.verdict,
            "overridden": changed_at is not None,
            "overridden_by": user_id,
            "overridden_at": changed_at,
            "auto_closed": triage.auto_closed,
            "hypothesis_count": hypothesis_count,
            "tool_call_count": tool_call_count,
            "completed_at": triage.completed_at,
            "time_to_verdict_seconds": _seconds_between(
                triage.first_started_at, triage.first_verdict_at
            ),
        }
    )


def _eval_error(triage: CaseTriage) -> str | None:
    if triage.status != TriageStatus.FAILED.value or not triage.error:
        return None
    if len(triage.error) <= TRIAGE_EVAL_ERROR_MAX_CHARS:
        return triage.error
    return triage.error[: TRIAGE_EVAL_ERROR_MAX_CHARS - 1] + "\u2026"


def _seconds_between(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds())
