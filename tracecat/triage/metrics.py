"""Funnel and evaluation metrics for agentic case triage.

An override is a ``verdict_changed`` case event that a person made directly
(not an agent, and not via a workflow or MCP) after the engine first scored
the case (``case_triage.first_scored_at``) and that is still the case's
latest verdict change. The final verdict is
the current ``case.verdict``; malicious (``TRUE_POSITIVE``) is the positive
class.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from tracecat.authz.controls import require_scope
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    Case,
    CaseEvent,
    CaseEventChange,
    CaseHypothesis,
    CaseObservation,
    CaseTriage,
    ChangeSet,
)
from tracecat.pagination import Page, PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.triage.constants import (
    BPS_SCALE,
    VERDICT_MALICIOUS,
    VERDICT_SUSPICIOUS,
    VERDICT_UNDECIDED,
)
from tracecat.triage.schemas import (
    TriageEvalMetricsRead,
    TriageEvalRowRead,
    TriageFunnelRead,
)

_VERDICT_FIELD_KEY = "verdict"
_DONE_STATUSES = (CaseStatus.CLOSED, CaseStatus.RESOLVED)
_NEEDS_REVIEW_VERDICTS = (VERDICT_UNDECIDED.value, VERDICT_SUSPICIOUS.value)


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
            # A verdict set before the engine first scored the case is the
            # engine's to replace. Null (never scored) compares as no match.
            latest.c.created_at > CaseTriage.first_scored_at,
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


class TriageMetricsService(BaseWorkspaceService):
    """Reads the triage funnel and the agent-versus-analyst evaluation."""

    service_name = "case_triage_metrics"

    @require_scope("case:read")
    async def get_funnel(
        self, *, start: datetime | None = None, end: datetime | None = None
    ) -> TriageFunnelRead:
        """Count the cases created in ``[start, end)`` at each funnel stage.

        - ``cases``: every case created in the range, triaged or not.
        - ``verdict_by_agent``: the engine decided (any verdict but unknown),
          no analyst has overridden it, and it is still the case's verdict.
        - ``auto_closed``: an auto-close rule closed the case.
        - ``needs_review``: the engine left it unknown or suspicious, no
          analyst has overridden it, and the case is still open.
        - ``overridden``: an analyst changed the verdict after the engine
          first scored the case, and that is still the latest change.
        """
        analyst = analyst_verdicts(self.workspace_id)
        scored = CaseTriage.engine_verdict.is_not(None)
        overridden = sa.and_(scored, analyst.c.case_id.is_not(None))
        statement = (
            sa.select(
                sa.func.count().label("cases"),
                _count(
                    sa.and_(
                        scored,
                        CaseTriage.engine_verdict != VERDICT_UNDECIDED.value,
                        sa.not_(overridden),
                        _final_verdict() == CaseTriage.engine_verdict,
                    )
                ).label("verdict_by_agent"),
                _count(CaseTriage.auto_closed.is_(True)).label("auto_closed"),
                _count(
                    sa.and_(
                        CaseTriage.engine_verdict.in_(_NEEDS_REVIEW_VERDICTS),
                        sa.not_(overridden),
                        Case.status.not_in(_DONE_STATUSES),
                    )
                ).label("needs_review"),
                _count(overridden).label("overridden"),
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
            verdict_by_agent=row.verdict_by_agent,
            auto_closed=row.auto_closed,
            needs_review=row.needs_review,
            overridden=row.overridden,
        )

    @require_scope("case:read")
    async def get_eval_metrics(
        self, *, start: datetime | None = None, end: datetime | None = None
    ) -> TriageEvalMetricsRead:
        """Score the engine verdict against the final verdict of reviewed cases.

        A case is reviewed once an analyst overrode the engine verdict, or
        closed or resolved the case without changing it. Cases the engine
        closed itself are not reviewed until someone overrides them.
        """
        analyst = analyst_verdicts(self.workspace_id)
        overridden = analyst.c.case_id.is_not(None)
        reviewed = sa.or_(
            overridden,
            sa.and_(Case.status.in_(_DONE_STATUSES), CaseTriage.auto_closed.is_(False)),
        )
        final = _final_verdict()
        malicious = VERDICT_MALICIOUS.value
        engine_positive = CaseTriage.engine_verdict == malicious
        final_positive = Case.verdict == VERDICT_MALICIOUS
        statement = (
            sa.select(
                sa.func.count().label("triaged"),
                _count(reviewed).label("reviewed"),
                _count(overridden).label("overridden"),
                _count(
                    sa.and_(
                        reviewed,
                        Case.verdict.is_not(None),
                        final == CaseTriage.engine_verdict,
                    )
                ).label("correct"),
                _count(sa.and_(reviewed, engine_positive)).label("engine_positive"),
                _count(sa.and_(reviewed, final_positive)).label("final_positive"),
                _count(sa.and_(reviewed, engine_positive, final_positive)).label(
                    "true_positive"
                ),
                _count(CaseTriage.auto_closed.is_(True)).label("auto_closed"),
                sa.func.avg(CaseTriage.confidence_bps).label("mean_confidence"),
            )
            .select_from(Case)
            .join(CaseTriage, CaseTriage.case_id == Case.id)
            .outerjoin(analyst, analyst.c.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                CaseTriage.engine_verdict.is_not(None),
                *_created_between(start, end),
            )
        )
        row = (await self.session.execute(statement)).one()
        return TriageEvalMetricsRead(
            triaged=row.triaged,
            reviewed=row.reviewed,
            overridden=row.overridden,
            accuracy_bps=ratio_bps(row.correct, row.reviewed),
            precision_bps=ratio_bps(row.true_positive, row.engine_positive),
            recall_bps=ratio_bps(row.true_positive, row.final_positive),
            override_rate_bps=ratio_bps(row.overridden, row.triaged),
            auto_close_rate_bps=ratio_bps(row.auto_closed, row.triaged),
            mean_confidence_bps=(
                None if row.mean_confidence is None else round(row.mean_confidence)
            ),
        )

    @require_scope("case:read")
    async def list_eval_rows(
        self,
        page: PageParams,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Page[TriageEvalRowRead]:
        """A page of scored cases, newest first, each with its engine and final verdict.

        Raises:
            PaginationError: The cursor is not valid for this list.
        """
        analyst = analyst_verdicts(self.workspace_id)
        hypothesis = aliased(CaseHypothesis)
        observation = aliased(CaseObservation)
        hypothesis_count = (
            sa.select(sa.func.count())
            .where(hypothesis.case_id == Case.id)
            .correlate(Case)
            .scalar_subquery()
        )
        observation_count = (
            sa.select(sa.func.count())
            .where(observation.case_id == Case.id)
            .correlate(Case)
            .scalar_subquery()
        )
        statement = (
            sa.select(
                Case,
                CaseTriage,
                analyst.c.user_id,
                analyst.c.changed_at,
                hypothesis_count,
                observation_count,
            )
            .join(CaseTriage, CaseTriage.case_id == Case.id)
            .outerjoin(analyst, analyst.c.case_id == Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                CaseTriage.engine_verdict.is_not(None),
                *_created_between(start, end),
            )
        )
        return await paginate(
            self.session,
            statement,
            page=page,
            order_by=(Case.created_at.desc(), Case.id.desc()),
            row_factory=_eval_row,
        )


def _eval_row(row: tuple[object, ...]) -> TriageEvalRowRead:
    case, triage, user_id, changed_at, hypothesis_count, observation_count = row
    if not isinstance(case, Case) or not isinstance(triage, CaseTriage):
        raise TypeError("Unexpected triage eval row")
    return TriageEvalRowRead.model_validate(
        {
            "case_id": case.id,
            "case_short_id": case.short_id,
            "case_summary": case.summary,
            "severity": case.severity,
            "case_status": case.status,
            "engine_verdict": triage.engine_verdict,
            "confidence_bps": triage.confidence_bps,
            "final_verdict": case.verdict,
            "overridden": changed_at is not None,
            "overridden_by": user_id,
            "overridden_at": changed_at,
            "auto_closed": triage.auto_closed,
            "hypothesis_count": hypothesis_count,
            "observation_count": observation_count,
            "completed_at": triage.completed_at,
        }
    )
