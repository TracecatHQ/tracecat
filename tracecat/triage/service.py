"""Services for agentic case triage: settings, hypotheses, observations and scoring."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.cases.enums import CaseSeverity, CaseStatus, CaseVerdict
from tracecat.cases.schemas import CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.db.models import (
    AgentPreset,
    Case,
    CaseHypothesis,
    CaseObservation,
    CaseTableRow,
    CaseTriage,
    CaseTriageQuery,
    CaseTriageSettings,
    HypothesisCard,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import BaseWorkspaceService
from tracecat.triage import engine
from tracecat.triage.constants import (
    DEFAULT_SEVERITY_PRIORS_BPS,
    MAX_HYPOTHESIS_DEPTH,
    MAX_QUERY_ERROR_CHARS,
    MAX_QUERY_SQL_CHARS,
    MAX_QUERY_TITLE_CHARS,
)
from tracecat.triage.enums import (
    CitationType,
    EvidenceLevel,
    HypothesisSource,
    HypothesisStatus,
    MitreTactic,
    ObservationDirection,
    TriageStatus,
    TriageTrigger,
)
from tracecat.triage.hooks import enqueue_triage, get_settings_row
from tracecat.triage.metrics import analyst_verdicts
from tracecat.triage.queries import cap_query_result
from tracecat.triage.schemas import (
    AutoCloseRule,
    CaseTriageRead,
    CaseTriageSettingsRead,
    CaseTriageSettingsUpdate,
    Citation,
    HypothesisCreate,
    HypothesisRead,
    ObservationCreate,
    ObservationRead,
    PastHypothesisRead,
    TriageQueryRead,
)

MAX_ENTITIES = 64
MAX_PAST_HYPOTHESES = 50
_CITATION_KEY_MAX_LENGTH = 512
_DONE_STATUSES = (CaseStatus.CLOSED, CaseStatus.RESOLVED)

_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\d)")
_IPV6_RE = re.compile(r"(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}(?![\w:])")
_HASH_RE = re.compile(
    r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40}|[0-9a-fA-F]{32})(?![0-9a-fA-F])"
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MARKED_RE = re.compile(
    r"\b(?:hostname|host|username|user|account)\s*[:=]\s*[\"'`]?([\w.$@\\/-]+)",
    re.IGNORECASE,
)


def extract_entities(text: str) -> list[str]:
    """Lower-cased entities named in ``text``, in order of first appearance.

    Finds IP addresses, MD5/SHA-1/SHA-256 hashes, email addresses, and hosts
    and users that are marked as such (``host: web-01``, ``user=alice``).
    """
    found: dict[str, None] = {}
    for pattern in (_IPV4_RE, _IPV6_RE):
        for match in pattern.finditer(text):
            try:
                address = ipaddress.ip_address(match.group(0))
            except ValueError:
                continue
            found[str(address)] = None
    for match in _HASH_RE.finditer(text):
        found[match.group(0).lower()] = None
    for match in _EMAIL_RE.finditer(text):
        found[match.group(0).lower().rstrip(".")] = None
    for match in _MARKED_RE.finditer(text):
        if value := match.group(1).lower().rstrip(".-/\\"):
            found[value] = None
    return list(found)[:MAX_ENTITIES]


def normalize_entities(entities: Iterable[str]) -> list[str]:
    """Trim, lower-case and deduplicate entities, as they are stored."""
    return list(
        dict.fromkeys(value for entity in entities if (value := entity.strip().lower()))
    )


def parent_technique(technique: str | None) -> str | None:
    """The parent technique of a MITRE technique ID (``T1059.001`` -> ``T1059``)."""
    if technique is None:
        return None
    return technique.strip().upper().split(".", 1)[0] or None


def citation_key(citation_type: CitationType, ref: str) -> str:
    """The normalized ``<type>:<ref>`` that identifies one piece of evidence."""
    normalized = " ".join(ref.split()).lower()
    key = f"{citation_type.value}:{normalized}"
    if len(key) > _CITATION_KEY_MAX_LENGTH:
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        key = f"{citation_type.value}:sha256:{digest}"
    return key


def _settings_read(row: CaseTriageSettings | None) -> CaseTriageSettingsRead:
    overrides = row.severity_priors_bps if row is not None else {}
    priors = {
        severity: engine.resolve_prior_bps(severity, overrides)
        for severity in DEFAULT_SEVERITY_PRIORS_BPS
    }
    if row is None:
        return CaseTriageSettingsRead(severity_priors_bps=priors)
    return CaseTriageSettingsRead(
        agent_preset_id=row.agent_preset_id,
        require_payload=row.require_payload,
        retriage_on_payload_change=row.retriage_on_payload_change,
        severity_priors_bps=priors,
        auto_close_rules=[
            AutoCloseRule.model_validate(rule) for rule in row.auto_close_rules
        ],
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

        ``severity_priors_bps`` replaces the stored overrides. Passing
        ``agent_preset_id`` as null turns triage off.

        Raises:
            TracecatValidationError: The agent preset is not in this workspace.
        """
        values = params.model_dump(exclude_unset=True, mode="json")
        # Null means "leave unchanged" for every field but the preset.
        values = {
            key: value
            for key, value in values.items()
            if value is not None or key == "agent_preset_id"
        }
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
    """Hypotheses, observations and the Bayesian score of a case."""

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

    async def _get_hypothesis(self, hypothesis_id: uuid.UUID) -> CaseHypothesis:
        hypothesis = await self.session.scalar(
            sa.select(CaseHypothesis).where(
                CaseHypothesis.id == hypothesis_id,
                CaseHypothesis.workspace_id == self.workspace_id,
            )
        )
        if hypothesis is None:
            raise TracecatNotFoundError(f"Hypothesis '{hypothesis_id}' not found")
        return hypothesis

    async def _list_hypothesis_rows(self, case_id: uuid.UUID) -> list[CaseHypothesis]:
        result = await self.session.scalars(
            sa.select(CaseHypothesis)
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
            )
            .order_by(CaseHypothesis.created_at, CaseHypothesis.id)
            .execution_options(populate_existing=True)
        )
        return list(result.all())

    async def _observations(
        self, case_ids: Sequence[uuid.UUID]
    ) -> list[CaseObservation]:
        if not case_ids:
            return []
        result = await self.session.scalars(
            sa.select(CaseObservation).where(
                CaseObservation.workspace_id == self.workspace_id,
                CaseObservation.case_id.in_(case_ids),
            )
        )
        return list(result.all())

    async def _counted_ids(self, case_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Observations the engine counts, scoring each case on its own."""
        by_case: dict[uuid.UUID, list[CaseObservation]] = {}
        for observation in await self._observations(case_ids):
            by_case.setdefault(observation.case_id, []).append(observation)
        counted: set[uuid.UUID] = set()
        for observations in by_case.values():
            # Which observations count does not depend on the prior.
            result = engine.score(
                DEFAULT_SEVERITY_PRIORS_BPS[CaseSeverity.UNKNOWN],
                _scoring_observations(observations),
            )
            counted.update(result.counted_ids)
        return counted

    # === Hypotheses ===

    @require_scope("case:update")
    async def create_hypothesis(
        self,
        case_id: uuid.UUID,
        params: HypothesisCreate,
        *,
        source: HypothesisSource,
        created_by: uuid.UUID | None = None,
        enqueue_trigger: TriageTrigger | None = None,
    ) -> HypothesisRead:
        """Add a hypothesis to a case's hypothesis graph.

        Args:
            case_id: The case.
            params: The hypothesis. A sub-technique is stored as its parent.
            source: Who wrote it.
            created_by: The analyst who wrote it; None for an agent.
            enqueue_trigger: Queue a triage run with this trigger in the same
                transaction.

        Raises:
            TracecatNotFoundError: The case does not exist.
            TracecatValidationError: The parent is not on this case or is too
                deep, or the card is not in this workspace.
        """
        case = await self._get_case(case_id)
        depth = 0
        if params.parent_id is not None:
            parent = await self.session.scalar(
                sa.select(CaseHypothesis).where(
                    CaseHypothesis.id == params.parent_id,
                    CaseHypothesis.workspace_id == self.workspace_id,
                    CaseHypothesis.case_id == case.id,
                )
            )
            if parent is None:
                raise TracecatValidationError(
                    f"Parent hypothesis '{params.parent_id}' not found on this case"
                )
            depth = parent.depth + 1
            if depth >= MAX_HYPOTHESIS_DEPTH:
                raise TracecatValidationError(
                    f"Hypotheses can be nested at most {MAX_HYPOTHESIS_DEPTH}"
                    " levels deep"
                )
        if params.card_id is not None:
            card = await self.session.scalar(
                sa.select(HypothesisCard.id).where(
                    HypothesisCard.id == params.card_id,
                    HypothesisCard.workspace_id == self.workspace_id,
                )
            )
            if card is None:
                raise TracecatValidationError(
                    f"Hypothesis card '{params.card_id}' not found in this workspace"
                )
        hypothesis = CaseHypothesis(
            workspace_id=self.workspace_id,
            case_id=case.id,
            parent_id=params.parent_id,
            card_id=params.card_id,
            depth=depth,
            title=params.title,
            statement=params.statement,
            kind=params.kind.value,
            status=HypothesisStatus.OPEN.value,
            source=source.value,
            mitre_tactic=params.mitre_tactic.value if params.mitre_tactic else None,
            mitre_technique=parent_technique(params.mitre_technique),
            entities=extract_entities(f"{params.title}\n{params.statement}"),
            created_by=created_by,
        )
        self.session.add(hypothesis)
        await self.session.flush()
        if enqueue_trigger is not None:
            await enqueue_triage(self.session, self.role, case.id, enqueue_trigger)
        await self.session.commit()
        await self.session.refresh(hypothesis)
        return _hypothesis_read(hypothesis, set(), observations=())

    @require_scope("case:read")
    async def list_hypotheses(self, case_id: uuid.UUID) -> list[HypothesisRead]:
        """A case's hypotheses, oldest first, each with its observations.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        rows = await self._list_hypothesis_rows(case.id)
        counted = await self._counted_ids([case.id])
        queries = _queries_by_hypothesis(await self._query_reads(case.id))
        return [
            _hypothesis_read(row, counted, queries=queries.get(row.id, ()))
            for row in rows
        ]

    @require_scope("case:update")
    async def update_hypothesis_status(
        self, hypothesis_id: uuid.UUID, status: HypothesisStatus
    ) -> HypothesisRead:
        """Set a hypothesis's status.

        Raises:
            TracecatNotFoundError: The hypothesis does not exist.
        """
        hypothesis = await self._get_hypothesis(hypothesis_id)
        hypothesis.status = status.value
        await self.session.commit()
        await self.session.refresh(hypothesis)
        observations = [
            observation
            for observation in await self._observations([hypothesis.case_id])
            if observation.hypothesis_id == hypothesis.id
        ]
        counted = await self._counted_ids([hypothesis.case_id])
        queries = _queries_by_hypothesis(await self._query_reads(hypothesis.case_id))
        return _hypothesis_read(
            hypothesis,
            counted,
            observations=observations,
            queries=queries.get(hypothesis.id, ()),
        )

    # === Observations ===

    @require_scope("case:update")
    async def add_observation(
        self,
        hypothesis_id: uuid.UUID,
        params: ObservationCreate,
        *,
        query_id: uuid.UUID | None = None,
        query_row_index: int | None = None,
    ) -> ObservationRead:
        """Record one cited piece of evidence for or against a hypothesis.

        Does not rescore the case; call ``recompute`` once the observations
        are in. ``counted`` on the result is therefore not yet known and left
        at its default.

        Raises:
            TracecatNotFoundError: The hypothesis does not exist.
            TracecatValidationError: The cited row is not linked to the case,
                the cited query row is not a stored row of a query on the
                case, or the level is decisive and the hypothesis is not linked to
                an enabled decisive card.
        """
        hypothesis = await self._get_hypothesis(hypothesis_id)
        if params.level is EvidenceLevel.DECISIVE and not (
            await self._has_decisive_card(hypothesis)
        ):
            raise TracecatValidationError(
                "A decisive observation needs a hypothesis linked to an enabled "
                "hypothesis card whose level is decisive",
                detail={"code": "observation_decisive_needs_card"},
            )
        ref = params.citation.ref.strip()
        if not ref:
            raise TracecatValidationError("The citation reference is empty")
        if params.citation.type is CitationType.LINKED_ROW:
            link_id = await self._linked_row_id(hypothesis.case_id, ref)
            if link_id is None:
                raise TracecatValidationError(
                    "The cited table row is not linked to this case"
                )
            ref = str(link_id)
        if query_id is not None:
            if params.citation.type is not CitationType.QUERY_RESULT:
                raise TracecatValidationError(
                    "Only a query_result citation can point at a stored query"
                )
            stored_rows = await self.session.scalar(
                sa.select(sa.func.jsonb_array_length(CaseTriageQuery.rows)).where(
                    CaseTriageQuery.id == query_id,
                    CaseTriageQuery.workspace_id == self.workspace_id,
                    CaseTriageQuery.case_id == hypothesis.case_id,
                )
            )
            if stored_rows is None:
                raise TracecatValidationError(
                    "The cited query was not run on this case"
                )
            if query_row_index is None or not 0 <= query_row_index < stored_rows:
                raise TracecatValidationError(
                    "The cited row is not a stored row of that query"
                )
        else:
            query_row_index = None
        observation = CaseObservation(
            workspace_id=self.workspace_id,
            case_id=hypothesis.case_id,
            hypothesis_id=hypothesis.id,
            tag=params.tag,
            summary=params.summary,
            mitre_tactic=params.mitre_tactic.value,
            mitre_technique=parent_technique(params.mitre_technique),
            direction=params.direction.value,
            level=params.level.value,
            citation_type=params.citation.type.value,
            citation_ref=ref,
            citation_key=citation_key(params.citation.type, ref),
            cited=True,
            query_id=query_id,
            query_row_index=query_row_index,
        )
        self.session.add(observation)
        await self.session.commit()
        await self.session.refresh(observation)
        return _observation_read(observation, {observation.id})

    # === Queries ===

    @require_scope("case:update")
    async def record_query(
        self,
        case_id: uuid.UUID,
        *,
        title: str,
        sql: str,
        hypothesis_id: uuid.UUID | None = None,
        agent_session_id: uuid.UUID | None = None,
        records: Sequence[object] = (),
        error: str | None = None,
        duration_ms: int = 0,
    ) -> TriageQueryRead:
        """Store one telemetry query run for a case, with its capped result.

        Failed queries are stored too, with ``error`` set and no rows. The
        stored rows are untrusted telemetry: show them as data and never put
        them in a model prompt.

        Args:
            hypothesis_id: The hypothesis the query tests, if any.
            records: What the query returned; cut to the stored caps.

        Raises:
            TracecatNotFoundError: The case does not exist.
            TracecatValidationError: The hypothesis is not on this case.
        """
        case = await self._get_case(case_id)
        await self.check_query_hypothesis(case.id, hypothesis_id)
        capped = cap_query_result(records)
        query = CaseTriageQuery(
            workspace_id=self.workspace_id,
            case_id=case.id,
            hypothesis_id=hypothesis_id,
            agent_session_id=agent_session_id,
            title=title.strip()[:MAX_QUERY_TITLE_CHARS],
            sql=sql[:MAX_QUERY_SQL_CHARS],
            columns=capped.columns,
            rows=capped.rows,
            row_count=capped.row_count,
            truncated=capped.truncated,
            error=error[:MAX_QUERY_ERROR_CHARS] if error else None,
            duration_ms=max(duration_ms, 0),
        )
        self.session.add(query)
        await self.session.commit()
        await self.session.refresh(query)
        return _query_read(query, ())

    async def check_query_hypothesis(
        self, case_id: uuid.UUID, hypothesis_id: uuid.UUID | None
    ) -> None:
        """Raise unless ``hypothesis_id`` is unset or a hypothesis of the case.

        Raises:
            TracecatValidationError: The hypothesis is not on this case.
        """
        if hypothesis_id is None:
            return
        found = await self.session.scalar(
            sa.select(CaseHypothesis.id).where(
                CaseHypothesis.id == hypothesis_id,
                CaseHypothesis.workspace_id == self.workspace_id,
                CaseHypothesis.case_id == case_id,
            )
        )
        if found is None:
            raise TracecatValidationError(
                "The hypothesis does not belong to this case",
                detail={"code": "query_hypothesis_not_on_case"},
            )

    async def _query_reads(self, case_id: uuid.UUID) -> list[TriageQueryRead]:
        """A case's stored queries, oldest first, in two statements."""
        queries = (
            await self.session.scalars(
                sa.select(CaseTriageQuery)
                .where(
                    CaseTriageQuery.workspace_id == self.workspace_id,
                    CaseTriageQuery.case_id == case_id,
                )
                .order_by(CaseTriageQuery.created_at, CaseTriageQuery.surrogate_id)
            )
        ).all()
        if not queries:
            return []
        cited: dict[uuid.UUID, set[int]] = {}
        for query_id, row_index in await self.session.execute(
            sa.select(CaseObservation.query_id, CaseObservation.query_row_index).where(
                CaseObservation.workspace_id == self.workspace_id,
                CaseObservation.case_id == case_id,
                CaseObservation.query_id.is_not(None),
                CaseObservation.query_row_index.is_not(None),
            )
        ):
            cited.setdefault(query_id, set()).add(row_index)
        return [_query_read(query, cited.get(query.id, ())) for query in queries]

    async def _has_decisive_card(self, hypothesis: CaseHypothesis) -> bool:
        if hypothesis.card_id is None:
            return False
        card_id = await self.session.scalar(
            sa.select(HypothesisCard.id).where(
                HypothesisCard.id == hypothesis.card_id,
                HypothesisCard.workspace_id == self.workspace_id,
                HypothesisCard.enabled.is_(True),
                HypothesisCard.level == EvidenceLevel.DECISIVE.value,
            )
        )
        return card_id is not None

    async def _linked_row_id(self, case_id: uuid.UUID, ref: str) -> uuid.UUID | None:
        """The ``case_table_row`` link a citation names, if it is on the case."""
        try:
            link_id = uuid.UUID(ref)
        except ValueError:
            return None
        return await self.session.scalar(
            sa.select(CaseTableRow.id).where(
                CaseTableRow.id == link_id, CaseTableRow.case_id == case_id
            )
        )

    async def _mark_unlinked_uncited(
        self, case_id: uuid.UUID, observations: Sequence[CaseObservation]
    ) -> None:
        """Stop counting observations whose cited row is no longer linked."""
        cited_links: dict[uuid.UUID, list[CaseObservation]] = {}
        for observation in observations:
            if (
                not observation.cited
                or observation.citation_type != CitationType.LINKED_ROW.value
            ):
                continue
            try:
                link_id = uuid.UUID(observation.citation_ref)
            except ValueError:
                observation.cited = False
                continue
            cited_links.setdefault(link_id, []).append(observation)
        if not cited_links:
            return
        linked = set(
            (
                await self.session.scalars(
                    sa.select(CaseTableRow.id).where(
                        CaseTableRow.case_id == case_id,
                        CaseTableRow.id.in_(cited_links),
                    )
                )
            ).all()
        )
        for link_id, cited in cited_links.items():
            if link_id not in linked:
                for observation in cited:
                    observation.cited = False

    # === Scoring ===

    @require_scope("case:read")
    async def get_triage(self, case_id: uuid.UUID) -> CaseTriageRead | None:
        """A case's triage state with its hypotheses and observations.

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
        rows = await self._list_hypothesis_rows(triage.case_id)
        counted = await self._counted_ids([triage.case_id])
        queries = _queries_by_hypothesis(await self._query_reads(triage.case_id))
        return CaseTriageRead.model_validate(
            {
                "case_id": triage.case_id,
                "status": triage.status,
                "trigger": triage.trigger,
                "run_count": triage.run_count,
                "agent_preset_id": triage.agent_preset_id,
                "agent_session_id": triage.agent_session_id,
                "prior_bps": triage.prior_bps,
                "posterior_bps": triage.posterior_bps,
                "confidence_bps": triage.confidence_bps,
                "engine_verdict": triage.engine_verdict,
                "engine_version": triage.engine_version,
                "auto_closed": triage.auto_closed,
                "error": triage.error,
                "started_at": triage.started_at,
                "completed_at": triage.completed_at,
                "time_to_verdict_seconds": _time_to_verdict_seconds(triage),
                "hypotheses": [
                    _hypothesis_read(row, counted, queries=queries.get(row.id, ()))
                    for row in rows
                ],
                "queries": queries.get(None, ()),
            }
        )

    async def _analyst_holds_verdict(self, case_id: uuid.UUID) -> bool:
        """Whether the case's latest verdict change was a person's direct edit."""
        analyst = analyst_verdicts(self.workspace_id, [case_id])
        return (await self.session.scalar(sa.select(analyst.c.case_id))) is not None

    @require_scope("case:update")
    async def recompute(self, case_id: uuid.UUID) -> CaseTriageRead:
        """Rescore a case from its observations and write the verdict.

        The engine result is always stored on ``case_triage``. ``case.verdict``
        is written through ``CasesService`` as the current actor, unless an
        analyst changed the verdict after the engine last scored the case;
        then the analyst's verdict stays and the case is not auto-closed.
        A case whose closure requirements are not met is left open.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self.cases.get_case(case_id, for_update=True)
        if case is None:
            raise TracecatNotFoundError(f"Case '{case_id}' not found")
        settings = await get_settings_row(self.session, self.workspace_id)
        triage = await self._get_triage_row(case.id)
        if triage is None:
            triage = CaseTriage(
                workspace_id=self.workspace_id,
                case_id=case.id,
                status=TriageStatus.COMPLETED.value,
                trigger=TriageTrigger.CASE_CREATED.value,
                agent_preset_id=settings.agent_preset_id if settings else None,
            )
            self.session.add(triage)
        analyst_holds = (
            triage.engine_verdict is not None
            and await self._analyst_holds_verdict(case.id)
        )

        observations = await self._observations([case.id])
        await self._mark_unlinked_uncited(case.id, observations)
        result = engine.score(
            engine.resolve_prior_bps(
                case.severity, settings.severity_priors_bps if settings else None
            ),
            _scoring_observations(observations),
        )
        triage.prior_bps = result.prior_bps
        triage.posterior_bps = result.posterior_bps
        triage.confidence_bps = result.confidence_bps
        triage.engine_verdict = result.verdict.value
        triage.engine_version = result.engine_version
        if triage.first_scored_at is None:
            # Verdict changes are compared against this, so use the wall
            # clock like case events do, not the transaction start.
            triage.first_scored_at = datetime.now(UTC)
        await self.session.flush()

        if not analyst_holds and case.verdict != result.verdict:
            # Commits the score together with the verdict and its event.
            case = await self.cases.update_case(
                case, CaseUpdate(verdict=result.verdict)
            )
        else:
            await self.session.commit()

        rules = settings.auto_close_rules if settings else []
        if (
            not analyst_holds
            and case.status not in _DONE_STATUSES
            and _auto_closes(rules, result.verdict, result.confidence_bps)
        ):
            await self._auto_close(case)

        triage = await self._get_triage_row(case_id)
        if triage is None:
            raise TracecatNotFoundError(f"Case '{case_id}' has no triage state")
        await self.session.refresh(triage)
        return await self._triage_read(triage)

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

    # === Related past hypotheses ===

    @require_scope("case:read")
    async def search_past_hypotheses(
        self,
        *,
        entities: Sequence[str] = (),
        query: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        exclude_case_id: uuid.UUID | None = None,
        limit: int = 20,
    ) -> list[PastHypothesisRead]:
        """Find hypotheses on other cases that share entities or wording.

        A hypothesis matches when it names one of ``entities`` or its title
        and statement match ``query`` (web search syntax, exact words).
        Results are leads for the agent, newest first.

        Args:
            entities: Users, hosts, IPs, hashes or emails to look for.
            query: Words to look for in the title and statement.
            since: Only hypotheses created at or after this time.
            until: Only hypotheses created before this time.
            exclude_case_id: Leave out this case's own hypotheses.
            limit: Most results to return, capped at ``MAX_PAST_HYPOTHESES``.
        """
        wanted = normalize_entities(entities)
        text_query = query.strip() if query else ""
        matches: list[sa.ColumnElement[bool]] = []
        if wanted:
            matches.append(
                CaseHypothesis.entities.op("&&")(sa.cast(wanted, ARRAY(sa.Text)))
            )
        if text_query:
            matches.append(
                CaseHypothesis.search_tsv.op("@@")(
                    sa.func.websearch_to_tsquery(
                        sa.literal_column("'pg_catalog.simple'::regconfig"), text_query
                    )
                )
            )
        if not matches:
            return []

        statement = (
            sa.select(CaseHypothesis, Case)
            .join(Case, Case.id == CaseHypothesis.case_id)
            .where(
                CaseHypothesis.workspace_id == self.workspace_id,
                Case.workspace_id == self.workspace_id,
                sa.or_(*matches),
            )
            .order_by(CaseHypothesis.created_at.desc(), CaseHypothesis.id.desc())
            .limit(max(1, min(limit, MAX_PAST_HYPOTHESES)))
        )
        if since is not None:
            statement = statement.where(CaseHypothesis.created_at >= since)
        if until is not None:
            statement = statement.where(CaseHypothesis.created_at < until)
        if exclude_case_id is not None:
            statement = statement.where(CaseHypothesis.case_id != exclude_case_id)
        rows = (await self.session.execute(statement)).tuples().all()
        if not rows:
            return []

        case_ids = list({case.id for _, case in rows})
        counted = await self._counted_ids(case_ids)
        analyst = analyst_verdicts(self.workspace_id, case_ids)
        overridden = set(
            (
                await self.session.scalars(
                    sa.select(analyst.c.case_id)
                    .join(CaseTriage, CaseTriage.case_id == analyst.c.case_id)
                    .where(CaseTriage.engine_verdict.is_not(None))
                )
            ).all()
        )
        wanted_set = set(wanted)
        return [
            PastHypothesisRead(
                hypothesis=_hypothesis_read(hypothesis, counted),
                case_id=case.id,
                case_short_id=case.short_id,
                case_summary=case.summary,
                case_status=case.status,
                case_verdict=case.verdict,
                analyst_overrode_verdict=case.id in overridden,
                matched_entities=[
                    entity for entity in hypothesis.entities if entity in wanted_set
                ],
            )
            for hypothesis, case in rows
        ]

    # === Runs ===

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


def _auto_closes(
    rules: Sequence[dict[str, object]],
    verdict: CaseVerdict,
    confidence_bps: int | None,
) -> bool:
    # An undecided verdict has no confidence, so no rule can close on it.
    if confidence_bps is None:
        return False
    for raw in rules:
        rule = AutoCloseRule.model_validate(raw)
        if rule.verdict == verdict and confidence_bps >= rule.min_confidence_bps:
            return True
    return False


def _scoring_observations(
    observations: Iterable[CaseObservation],
) -> list[engine.ScoringObservation]:
    return [
        engine.ScoringObservation(
            id=observation.id,
            mitre_tactic=MitreTactic(observation.mitre_tactic),
            direction=ObservationDirection(observation.direction),
            level=EvidenceLevel(observation.level),
            citation_key=observation.citation_key,
            cited=observation.cited,
        )
        for observation in observations
    ]


def _observation_read(
    observation: CaseObservation, counted: set[uuid.UUID]
) -> ObservationRead:
    return ObservationRead(
        id=observation.id,
        hypothesis_id=observation.hypothesis_id,
        tag=observation.tag,
        summary=observation.summary,
        mitre_tactic=MitreTactic(observation.mitre_tactic),
        mitre_technique=observation.mitre_technique,
        direction=ObservationDirection(observation.direction),
        level=EvidenceLevel(observation.level),
        citation=Citation(
            type=CitationType(observation.citation_type), ref=observation.citation_ref
        ),
        cited=observation.cited,
        counted=observation.id in counted,
        query_id=observation.query_id,
        query_row_index=observation.query_row_index,
        created_at=observation.created_at,
    )


def _query_read(query: CaseTriageQuery, cited: Iterable[int]) -> TriageQueryRead:
    return TriageQueryRead(
        id=query.id,
        hypothesis_id=query.hypothesis_id,
        title=query.title,
        sql=query.sql,
        columns=query.columns,
        rows=query.rows,
        row_count=query.row_count,
        truncated=query.truncated,
        error=query.error,
        duration_ms=query.duration_ms,
        created_at=query.created_at,
        cited_row_indexes=sorted(cited),
    )


def _queries_by_hypothesis(
    queries: Iterable[TriageQueryRead],
) -> dict[uuid.UUID | None, list[TriageQueryRead]]:
    grouped: dict[uuid.UUID | None, list[TriageQueryRead]] = {}
    for query in queries:
        grouped.setdefault(query.hypothesis_id, []).append(query)
    return grouped


def _time_to_verdict_seconds(triage: CaseTriage) -> int | None:
    start, end = triage.first_started_at, triage.first_scored_at
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds())


def _hypothesis_read(
    hypothesis: CaseHypothesis,
    counted: set[uuid.UUID],
    *,
    observations: Sequence[CaseObservation] | None = None,
    queries: Sequence[TriageQueryRead] = (),
) -> HypothesisRead:
    if observations is None:
        observations = hypothesis.observations
    return HypothesisRead.model_validate(
        {
            "id": hypothesis.id,
            "case_id": hypothesis.case_id,
            "parent_id": hypothesis.parent_id,
            "card_id": hypothesis.card_id,
            "depth": hypothesis.depth,
            "title": hypothesis.title,
            "statement": hypothesis.statement,
            "kind": hypothesis.kind,
            "status": hypothesis.status,
            "source": hypothesis.source,
            "mitre_tactic": hypothesis.mitre_tactic,
            "mitre_technique": hypothesis.mitre_technique,
            "entities": hypothesis.entities,
            "created_by": hypothesis.created_by,
            "created_at": hypothesis.created_at,
            "updated_at": hypothesis.updated_at,
            "observations": [
                _observation_read(observation, counted)
                for observation in sorted(
                    observations, key=lambda o: (o.created_at, o.id)
                )
            ],
            "queries": queries,
        }
    )
