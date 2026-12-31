"""Services for agentic case triage: settings, hypotheses, facts and scoring."""

from __future__ import annotations

import hashlib
import ipaddress
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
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
    CaseEvidence,
    CaseFact,
    CaseHypothesis,
    CaseIntent,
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
    CoverageGap,
    EvidenceDirection,
    EvidenceLevel,
    EvidenceStance,
    HypothesisKind,
    HypothesisSource,
    HypothesisStatus,
    IntentOutcome,
    IntentStatus,
    MitreTactic,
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
    EvidenceCreate,
    EvidenceRead,
    FactCreate,
    FactRead,
    HypothesisCreate,
    HypothesisCreateRead,
    HypothesisRead,
    IntentCreate,
    IntentRead,
    PastHypothesisRead,
    TriageQueryRead,
    UntestedHypothesisRead,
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


@dataclass(frozen=True, slots=True)
class RecordedFact:
    """A fact as stored, and whether this call created it."""

    fact: FactRead
    created: bool


type Counted = Mapping[uuid.UUID, EvidenceDirection]
"""Counted evidence row IDs and the direction each moved the score."""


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
    """Hypotheses, facts, evidence and the Bayesian score of a case."""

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

    async def _evidence_rows(self, case_ids: Sequence[uuid.UUID]) -> list[CaseEvidence]:
        if not case_ids:
            return []
        result = await self.session.scalars(
            sa.select(CaseEvidence)
            .where(
                CaseEvidence.workspace_id == self.workspace_id,
                CaseEvidence.case_id.in_(case_ids),
            )
            .execution_options(populate_existing=True)
        )
        return list(result.all())

    async def _facts(self, case_id: uuid.UUID) -> list[CaseFact]:
        result = await self.session.scalars(
            sa.select(CaseFact)
            .where(
                CaseFact.workspace_id == self.workspace_id,
                CaseFact.case_id == case_id,
            )
            .order_by(CaseFact.created_at, CaseFact.surrogate_id)
            .execution_options(populate_existing=True)
        )
        return list(result.all())

    async def _scoring_evidence(
        self, case_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[engine.ScoringEvidence]]:
        """The engine's input for each case that has evidence."""
        evidence = await self._evidence_rows(case_ids)
        if not evidence:
            return {}
        nodes = {
            hypothesis_id: _HypothesisNode(
                parent_id=parent_id,
                kind=HypothesisKind(kind),
                tactic=MitreTactic(tactic) if tactic else None,
            )
            for hypothesis_id, parent_id, kind, tactic in (
                await self.session.execute(
                    sa.select(
                        CaseHypothesis.id,
                        CaseHypothesis.parent_id,
                        CaseHypothesis.kind,
                        CaseHypothesis.mitre_tactic,
                    ).where(
                        CaseHypothesis.workspace_id == self.workspace_id,
                        CaseHypothesis.case_id.in_(case_ids),
                    )
                )
            ).tuples()
        }
        by_case: dict[uuid.UUID, list[engine.ScoringEvidence]] = {}
        for evidence_row in evidence:
            node = nodes[evidence_row.hypothesis_id]
            by_case.setdefault(evidence_row.case_id, []).append(
                engine.ScoringEvidence(
                    id=evidence_row.id,
                    fact_key=evidence_row.fact.citation_key,
                    hypothesis_kind=node.kind,
                    stance=EvidenceStance(evidence_row.stance),
                    level=EvidenceLevel(evidence_row.level),
                    slot=node.tactic or _root_id(nodes, evidence_row.hypothesis_id),
                    cited=evidence_row.fact.cited,
                )
            )
        return by_case

    async def _counted(self, case_ids: Sequence[uuid.UUID]) -> Counted:
        """Evidence the engine counts, scoring each case on its own."""
        counted: dict[uuid.UUID, EvidenceDirection] = {}
        for evidence in (await self._scoring_evidence(case_ids)).values():
            # Which evidence count does not depend on the prior.
            result = engine.score(
                DEFAULT_SEVERITY_PRIORS_BPS[CaseSeverity.UNKNOWN], evidence
            )
            counted.update(result.counted_directions)
        return counted

    async def preview_score(self, case_id: uuid.UUID) -> engine.ScoreResult:
        """The score the engine would give the case now. Writes nothing.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        settings = await get_settings_row(self.session, self.workspace_id)
        scoring = await self._scoring_evidence([case.id])
        return engine.score(
            engine.resolve_prior_bps(
                case.severity, settings.severity_priors_bps if settings else None
            ),
            scoring.get(case.id, ()),
            benign_covered=not await self.untested_malicious(case.id),
        )

    async def untested_malicious(
        self, case_id: uuid.UUID
    ) -> list[UntestedHypothesisRead]:
        """Malicious hypotheses that still block a benign verdict, oldest first.

        Benign says no attack happened, so every malicious hypothesis on the
        case, whoever wrote it, must be tested before the verdict can be
        benign. A malicious hypothesis is tested when both hold:

        - its status is no longer open (supported, refuted or inconclusive);
        - it was checked: it has a completed intent (a query that ran, even
          one that returned no records) or at least one evidence row.

        A failed query is not a check, so a hypothesis whose every query
        failed is untested. Refuted and inconclusive hypotheses are tested
        once checked. A child hypothesis is judged on its own, exactly like a
        root: a tested parent does not cover it.
        """
        hypotheses = (
            (
                await self.session.execute(
                    sa.select(
                        CaseHypothesis.id,
                        CaseHypothesis.title,
                        CaseHypothesis.status,
                    )
                    .where(
                        CaseHypothesis.workspace_id == self.workspace_id,
                        CaseHypothesis.case_id == case_id,
                        CaseHypothesis.kind == HypothesisKind.MALICIOUS.value,
                    )
                    .order_by(CaseHypothesis.created_at, CaseHypothesis.surrogate_id)
                )
            )
            .tuples()
            .all()
        )
        if not hypotheses:
            return []
        checked = set(
            await self.session.scalars(
                sa.select(CaseIntent.hypothesis_id)
                .where(
                    CaseIntent.workspace_id == self.workspace_id,
                    CaseIntent.case_id == case_id,
                    CaseIntent.status == IntentStatus.COMPLETED.value,
                    CaseIntent.hypothesis_id.is_not(None),
                )
                .union(
                    sa.select(CaseEvidence.hypothesis_id).where(
                        CaseEvidence.workspace_id == self.workspace_id,
                        CaseEvidence.case_id == case_id,
                    )
                )
            )
        )
        untested: list[UntestedHypothesisRead] = []
        for hypothesis_id, title, status in hypotheses:
            if status == HypothesisStatus.OPEN.value:
                reason = CoverageGap.OPEN
            elif hypothesis_id not in checked:
                reason = CoverageGap.NOT_CHECKED
            else:
                continue
            untested.append(
                UntestedHypothesisRead(
                    hypothesis_id=hypothesis_id, title=title, reason=reason
                )
            )
        return untested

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
    ) -> HypothesisCreateRead:
        """Add a hypothesis to a case's hypothesis graph.

        Args:
            case_id: The case.
            params: The hypothesis. A sub-technique is stored as its parent.
            source: Who wrote it.
            created_by: The analyst who wrote it; None for an agent.
            enqueue_trigger: Queue a triage run with this trigger in the same
                transaction.

        Returns:
            The hypothesis, with ``triage_queued`` saying whether a run was
            queued.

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
        triage_queued = False
        if enqueue_trigger is not None:
            triage_queued = await enqueue_triage(
                self.session, self.role, case.id, enqueue_trigger
            )
        await self.session.commit()
        await self.session.refresh(hypothesis)
        read = _hypothesis_read(hypothesis, {}, evidence=())
        return HypothesisCreateRead(**read.model_dump(), triage_queued=triage_queued)

    @require_scope("case:read")
    async def list_hypotheses(self, case_id: uuid.UUID) -> list[HypothesisRead]:
        """A case's hypotheses, oldest first, each with its weighed facts.

        Raises:
            TracecatNotFoundError: The case does not exist.
        """
        case = await self._get_case(case_id)
        rows = await self._list_hypothesis_rows(case.id)
        counted = await self._counted([case.id])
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
        evidence = [
            evidence_row
            for evidence_row in await self._evidence_rows([hypothesis.case_id])
            if evidence_row.hypothesis_id == hypothesis.id
        ]
        counted = await self._counted([hypothesis.case_id])
        queries = _queries_by_hypothesis(await self._query_reads(hypothesis.case_id))
        return _hypothesis_read(
            hypothesis,
            counted,
            evidence=evidence,
            queries=queries.get(hypothesis.id, ()),
        )

    # === Intents ===

    @require_scope("case:update")
    async def record_intent(
        self,
        case_id: uuid.UUID,
        params: IntentCreate,
        *,
        agent_session_id: uuid.UUID | None = None,
    ) -> IntentRead:
        """Store what a check is for, before the check runs.

        Raises:
            TracecatNotFoundError: The case does not exist.
            TracecatValidationError: The hypothesis is not on this case.
        """
        case = await self._get_case(case_id)
        await self.check_query_hypothesis(case.id, params.hypothesis_id)
        intent = CaseIntent(
            workspace_id=self.workspace_id,
            case_id=case.id,
            hypothesis_id=params.hypothesis_id,
            agent_session_id=agent_session_id,
            question=params.question.strip()[:MAX_QUERY_TITLE_CHARS],
            supports_if=params.supports_if,
            refutes_if=params.refutes_if,
            status=IntentStatus.PENDING.value,
        )
        self.session.add(intent)
        await self.session.commit()
        await self.session.refresh(intent)
        return _intent_read(intent)

    async def _intent_reads(self, case_id: uuid.UUID) -> list[IntentRead]:
        intents = await self.session.scalars(
            sa.select(CaseIntent)
            .where(
                CaseIntent.workspace_id == self.workspace_id,
                CaseIntent.case_id == case_id,
            )
            .order_by(CaseIntent.created_at, CaseIntent.surrogate_id)
        )
        return [_intent_read(intent) for intent in intents.all()]

    # === Facts and evidence ===

    @require_scope("case:update")
    async def record_fact(
        self,
        case_id: uuid.UUID,
        params: FactCreate,
        *,
        query_id: uuid.UUID | None = None,
        query_row_index: int | None = None,
    ) -> RecordedFact:
        """Record one cited record of a case, or return the fact that cites it.

        A case has one fact per citation: citing the same record again reuses
        the stored fact and keeps its statement. A fact alone does not move
        the score; weigh it with ``weigh_fact``.

        Raises:
            TracecatNotFoundError: The case does not exist.
            TracecatValidationError: The cited row is not linked to the case,
                or the cited query row is not a stored row of a query on the
                case.
        """
        case = await self._get_case(case_id)
        ref = params.citation.ref.strip()
        if not ref:
            raise TracecatValidationError("The citation reference is empty")
        if params.citation.type is CitationType.LINKED_ROW:
            link_id = await self._linked_row_id(case.id, ref)
            if link_id is None:
                raise TracecatValidationError(
                    "The cited table row is not linked to this case"
                )
            ref = str(link_id)
        intent_id: uuid.UUID | None = None
        if query_id is not None:
            if params.citation.type is not CitationType.QUERY_RESULT:
                raise TracecatValidationError(
                    "Only a query_result citation can point at a stored query"
                )
            stored = (
                (
                    await self.session.execute(
                        sa.select(
                            sa.func.jsonb_array_length(CaseTriageQuery.rows),
                            CaseTriageQuery.intent_id,
                        ).where(
                            CaseTriageQuery.id == query_id,
                            CaseTriageQuery.workspace_id == self.workspace_id,
                            CaseTriageQuery.case_id == case.id,
                        )
                    )
                )
                .tuples()
                .one_or_none()
            )
            if stored is None:
                raise TracecatValidationError(
                    "The cited query was not run on this case"
                )
            stored_rows, intent_id = stored
            if query_row_index is None or not 0 <= query_row_index < stored_rows:
                raise TracecatValidationError(
                    "The cited row is not a stored row of that query"
                )
        else:
            query_row_index = None
        key = citation_key(params.citation.type, ref)
        fact_id = await self.session.scalar(
            pg_insert(CaseFact)
            .values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                case_id=case.id,
                intent_id=intent_id,
                statement=params.statement,
                citation_type=params.citation.type.value,
                citation_ref=ref,
                citation_key=key,
                cited=True,
                query_id=query_id,
                query_row_index=query_row_index,
            )
            .on_conflict_do_nothing(constraint="uq_case_fact_citation")
            .returning(CaseFact.id)
        )
        created = fact_id is not None
        fact = await self.session.scalar(
            sa.select(CaseFact)
            .where(
                CaseFact.workspace_id == self.workspace_id,
                CaseFact.case_id == case.id,
                CaseFact.citation_key == key,
            )
            .execution_options(populate_existing=True)
        )
        if fact is None:
            raise TracecatNotFoundError("The fact could not be stored")
        # The citation was just checked again, so the evidence is there.
        fact.cited = True
        await self.session.commit()
        await self.session.refresh(fact)
        return RecordedFact(fact=_fact_read(fact, counted=False), created=created)

    @require_scope("case:update")
    async def weigh_fact(
        self, fact_id: uuid.UUID, params: EvidenceCreate
    ) -> EvidenceRead:
        """Say how a fact bears on a hypothesis of the same case.

        A fact has one evidence row per hypothesis: weighing it again against
        the same hypothesis replaces the earlier one. Does not rescore
        the case; ``counted`` on the result is left at its default.

        Raises:
            TracecatNotFoundError: The fact or the hypothesis does not exist.
            TracecatValidationError: The fact and the hypothesis are on
                different cases, or the level is decisive and the hypothesis
                is not linked to an enabled decisive card.
        """
        fact = await self.session.scalar(
            sa.select(CaseFact).where(
                CaseFact.id == fact_id, CaseFact.workspace_id == self.workspace_id
            )
        )
        if fact is None:
            raise TracecatNotFoundError(f"Fact '{fact_id}' not found")
        hypothesis = await self._get_hypothesis(params.hypothesis_id)
        if hypothesis.case_id != fact.case_id:
            raise TracecatValidationError(
                "The fact and the hypothesis are on different cases",
                detail={"code": "evidence_hypothesis_not_on_case"},
            )
        level = params.level
        if params.stance is EvidenceStance.NEUTRAL:
            # A neutral reading has no strength.
            level = EvidenceLevel.INFORMATIONAL
        if level is EvidenceLevel.DECISIVE and not (
            await self._has_decisive_card(hypothesis)
        ):
            raise TracecatValidationError(
                "Decisive evidence needs a hypothesis linked to an enabled "
                "hypothesis card whose level is decisive",
                detail={"code": "evidence_decisive_needs_card"},
            )
        values = {
            "stance": params.stance.value,
            "level": level.value,
            "reasoning": params.reasoning,
        }
        evidence_id = await self.session.scalar(
            pg_insert(CaseEvidence)
            .values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                case_id=fact.case_id,
                fact_id=fact.id,
                hypothesis_id=hypothesis.id,
                **values,
            )
            .on_conflict_do_update(
                constraint="uq_case_evidence_fact_hypothesis",
                set_={**values, "updated_at": sa.func.now()},
            )
            .returning(CaseEvidence.id)
        )
        await self.session.commit()
        evidence_row = await self.session.scalar(
            sa.select(CaseEvidence)
            .where(CaseEvidence.id == evidence_id)
            .execution_options(populate_existing=True)
        )
        if evidence_row is None:
            raise TracecatNotFoundError("The evidence could not be stored")
        return _evidence_read(evidence_row, {})

    # === Queries ===

    @require_scope("case:update")
    async def record_query(
        self,
        case_id: uuid.UUID,
        *,
        title: str,
        sql: str,
        hypothesis_id: uuid.UUID | None = None,
        intent_id: uuid.UUID | None = None,
        agent_session_id: uuid.UUID | None = None,
        records: Sequence[object] | None = (),
        error: str | None = None,
        duration_ms: int = 0,
    ) -> TriageQueryRead:
        """Store one telemetry query run for a case, with its capped result.

        Failed queries are stored too, with ``error`` set and no rows. The
        stored rows are untrusted telemetry: show them as data and never put
        them in a model prompt.

        Args:
            hypothesis_id: The hypothesis the query tests, if any.
            intent_id: The intent stated before the query ran; it is marked
                completed, or failed when ``error`` is set.
            records: What the query returned; cut to the stored caps. None
                when the statement returned no result set; the intent then
                keeps a null ``row_count``.

        Raises:
            TracecatNotFoundError: The case does not exist.
            TracecatValidationError: The hypothesis or the intent is not on
                this case.
        """
        case = await self._get_case(case_id)
        await self.check_query_hypothesis(case.id, hypothesis_id)
        if intent_id is not None:
            intent = await self.session.scalar(
                sa.select(CaseIntent).where(
                    CaseIntent.id == intent_id,
                    CaseIntent.workspace_id == self.workspace_id,
                    CaseIntent.case_id == case.id,
                )
            )
            if intent is None:
                raise TracecatValidationError(
                    "The intent does not belong to this case",
                    detail={"code": "query_intent_not_on_case"},
                )
            intent.status = (
                IntentStatus.FAILED.value if error else IntentStatus.COMPLETED.value
            )
            if error is None and records is not None:
                # Zero is kept: "not found in this query" shows the hypothesis
                # was checked, though it is never a citable fact.
                intent.row_count = len(records)
        capped = cap_query_result(records or ())
        query = CaseTriageQuery(
            workspace_id=self.workspace_id,
            case_id=case.id,
            hypothesis_id=hypothesis_id,
            intent_id=intent_id,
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
            sa.select(CaseFact.query_id, CaseFact.query_row_index).where(
                CaseFact.workspace_id == self.workspace_id,
                CaseFact.case_id == case_id,
                CaseFact.query_id.is_not(None),
                CaseFact.query_row_index.is_not(None),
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

    async def _mark_unlinked_uncited(self, case_id: uuid.UUID) -> None:
        """Stop counting facts whose cited row is no longer linked."""
        cited_links: dict[uuid.UUID, list[CaseFact]] = {}
        for fact in await self._facts(case_id):
            if not fact.cited or fact.citation_type != CitationType.LINKED_ROW.value:
                continue
            try:
                link_id = uuid.UUID(fact.citation_ref)
            except ValueError:
                fact.cited = False
                continue
            cited_links.setdefault(link_id, []).append(fact)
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
        for link_id, facts in cited_links.items():
            if link_id not in linked:
                for fact in facts:
                    fact.cited = False
        await self.session.flush()

    # === Scoring ===

    @require_scope("case:read")
    async def get_triage(self, case_id: uuid.UUID) -> CaseTriageRead | None:
        """A case's triage state with its hypotheses, facts and intents.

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
        counted = await self._counted([triage.case_id])
        queries = _queries_by_hypothesis(await self._query_reads(triage.case_id))
        counted_facts = {
            evidence_row.fact_id
            for row in rows
            for evidence_row in row.evidence
            if evidence_row.id in counted
        }
        facts = await self._facts(triage.case_id)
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
                "untested_malicious": await self.untested_malicious(triage.case_id),
                "hypotheses": [
                    _hypothesis_read(row, counted, queries=queries.get(row.id, ()))
                    for row in rows
                ],
                "queries": queries.get(None, ()),
                "facts": [
                    _fact_read(fact, counted=fact.id in counted_facts) for fact in facts
                ],
                "intents": await self._intent_reads(triage.case_id),
            }
        )

    async def _analyst_holds_verdict(self, case_id: uuid.UUID) -> bool:
        """Whether the case's latest verdict change was a person's direct edit."""
        analyst = analyst_verdicts(self.workspace_id, [case_id])
        return (await self.session.scalar(sa.select(analyst.c.case_id))) is not None

    @require_scope("case:update")
    async def recompute(self, case_id: uuid.UUID) -> CaseTriageRead:
        """Rescore a case from its weighed facts and write the verdict.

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

        await self._mark_unlinked_uncited(case.id)
        scoring = await self._scoring_evidence([case.id])
        result = engine.score(
            engine.resolve_prior_bps(
                case.severity, settings.severity_priors_bps if settings else None
            ),
            scoring.get(case.id, ()),
            benign_covered=not await self.untested_malicious(case.id),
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
        counted = await self._counted(case_ids)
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


@dataclass(frozen=True, slots=True)
class _HypothesisNode:
    parent_id: uuid.UUID | None
    kind: HypothesisKind
    tactic: MitreTactic | None


def _root_id(
    nodes: Mapping[uuid.UUID, _HypothesisNode], hypothesis_id: uuid.UUID
) -> uuid.UUID:
    """The root of a hypothesis, which a tactic-less hypothesis is scored under."""
    current = hypothesis_id
    for _ in range(MAX_HYPOTHESIS_DEPTH):
        parent_id = nodes[current].parent_id
        if parent_id is None or parent_id not in nodes:
            break
        current = parent_id
    return current


def _intent_outcome(intent: CaseIntent) -> IntentOutcome | None:
    if intent.status != IntentStatus.COMPLETED.value or intent.row_count is None:
        return None
    return IntentOutcome.FOUND if intent.row_count else IntentOutcome.NOT_FOUND


def _intent_read(intent: CaseIntent) -> IntentRead:
    return IntentRead(
        id=intent.id,
        hypothesis_id=intent.hypothesis_id,
        question=intent.question,
        supports_if=intent.supports_if,
        refutes_if=intent.refutes_if,
        status=IntentStatus(intent.status),
        row_count=intent.row_count,
        outcome=_intent_outcome(intent),
        created_at=intent.created_at,
    )


def _fact_read(fact: CaseFact, *, counted: bool) -> FactRead:
    return FactRead(
        id=fact.id,
        intent_id=fact.intent_id,
        statement=fact.statement,
        citation=Citation(type=CitationType(fact.citation_type), ref=fact.citation_ref),
        cited=fact.cited,
        counted=counted,
        query_id=fact.query_id,
        query_row_index=fact.query_row_index,
        created_at=fact.created_at,
    )


def _evidence_read(evidence_row: CaseEvidence, counted: Counted) -> EvidenceRead:
    direction = counted.get(evidence_row.id)
    return EvidenceRead(
        id=evidence_row.id,
        fact_id=evidence_row.fact_id,
        hypothesis_id=evidence_row.hypothesis_id,
        stance=EvidenceStance(evidence_row.stance),
        level=EvidenceLevel(evidence_row.level),
        reasoning=evidence_row.reasoning,
        counted=direction is not None,
        counted_direction=direction,
        fact=_fact_read(evidence_row.fact, counted=direction is not None),
        created_at=evidence_row.created_at,
        updated_at=evidence_row.updated_at,
    )


def _query_read(query: CaseTriageQuery, cited: Iterable[int]) -> TriageQueryRead:
    return TriageQueryRead(
        id=query.id,
        hypothesis_id=query.hypothesis_id,
        intent_id=query.intent_id,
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
    counted: Counted,
    *,
    evidence: Sequence[CaseEvidence] | None = None,
    queries: Sequence[TriageQueryRead] = (),
) -> HypothesisRead:
    if evidence is None:
        evidence = hypothesis.evidence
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
            "evidence": [
                _evidence_read(evidence_row, counted)
                for evidence_row in sorted(evidence, key=lambda a: (a.created_at, a.id))
            ],
            "queries": queries,
        }
    )
