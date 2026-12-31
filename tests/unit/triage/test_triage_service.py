"""Service tests for agentic case triage: settings, scoring, search and metrics."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import orjson
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.cases.transfer.bundle import BundleReader
from tracecat_ee.cases.transfer.importer import CaseImporter
from tracecat_ee.cases.transfer.schemas import CaseImportJobCreate, CaseImportReport
from tracecat_ee.cases.transfer.types import BundleError

from scripts.triage_seed.metrics import CaseResult
from scripts.triage_seed.metrics import evaluate as evaluate_seeded
from scripts.triage_seed.scenarios import GroundTruth
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import (
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVerdict,
)
from tracecat.cases.rows.schemas import CaseTableRowInsertCreate
from tracecat.cases.rows.service import CaseTableRowsService
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    AgentPreset,
    Case,
    CaseEvent,
    CaseFact,
    CaseHypothesis,
    CaseTriage,
    ChangeSet,
    Workspace,
)
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import PageParams
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableRowInsert
from tracecat.tables.service import TablesService
from tracecat.triage import dispatch
from tracecat.triage.cards.service import HypothesisCardService
from tracecat.triage.constants import (
    BENIGN_THRESHOLD_BPS,
    DEFAULT_SEVERITY_PRIORS_BPS,
    ENGINE_VERSION,
    MAX_QUERY_CELL_CHARS,
    MAX_QUERY_ROWS,
    MAX_QUERY_ROWS_BYTES,
)
from tracecat.triage.enums import (
    CitationType,
    CoverageGap,
    EvidenceLevel,
    EvidenceStance,
    HypothesisKind,
    HypothesisSource,
    HypothesisStatus,
    IntentOutcome,
    IntentStatus,
    MitreTactic,
    TriageEvalOutcome,
    TriageStatus,
    TriageTrigger,
)
from tracecat.triage.hooks import PAYLOAD_REQUIRED_MESSAGE
from tracecat.triage.metrics import TriageMetricsService, ratio_bps
from tracecat.triage.queries import cap_query_result
from tracecat.triage.schemas import (
    AutoCloseRule,
    CaseTriageRead,
    CaseTriageSettingsUpdate,
    Citation,
    EvidenceCreate,
    EvidenceRead,
    FactCreate,
    HypothesisCardCreate,
    HypothesisCardUpdate,
    HypothesisCreate,
    HypothesisRead,
    IntentCreate,
    IntentRead,
)
from tracecat.triage.service import (
    CaseTriageService,
    CaseTriageSettingsService,
    citation_key,
    extract_entities,
    parent_technique,
)
from tracecat.triage.types import TriageEvalFilters

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture
async def engine_role(svc_role: Role) -> Role:
    """The triage run's identity: not a person, so its writes are not analyst edits."""
    return Role(
        type="service_account",
        workspace_id=svc_role.workspace_id,
        organization_id=svc_role.organization_id,
        service_account_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


@pytest.fixture
async def cases(session: AsyncSession, svc_role: Role) -> CasesService:
    return CasesService(session=session, role=svc_role)


@pytest.fixture
async def settings(session: AsyncSession, svc_role: Role) -> CaseTriageSettingsService:
    return CaseTriageSettingsService(session=session, role=svc_role)


@pytest.fixture
async def triage(session: AsyncSession, engine_role: Role) -> CaseTriageService:
    return CaseTriageService(session=session, role=engine_role)


@pytest.fixture
async def dispatched(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, str]]:
    calls: list[tuple[uuid.UUID, str]] = []

    async def record(role: Role, case_id: uuid.UUID, trigger: TriageTrigger) -> None:
        calls.append((case_id, trigger.value))

    monkeypatch.setattr(dispatch, "dispatch_triage", record)
    return calls


async def _preset(session: AsyncSession, workspace_id: uuid.UUID) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=workspace_id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    await session.refresh(preset)
    return preset


async def _case(
    cases: CasesService,
    *,
    severity: CaseSeverity = CaseSeverity.MEDIUM,
    payload: dict[str, Any] | None = None,
    parent_id: uuid.UUID | None = None,
) -> Case:
    return await cases.create_case(
        CaseCreate(
            summary="Suspicious sign-in",
            description="Sign-in from a new device",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=severity,
            payload=payload,
            parent_id=parent_id,
        )
    )


def _hypothesis(title: str = "Credential theft", **kwargs: Any) -> HypothesisCreate:
    return HypothesisCreate.model_validate(
        {"title": title, "kind": HypothesisKind.MALICIOUS, **kwargs}
    )


@dataclass(frozen=True, slots=True)
class _Observation:
    """A cited fact and how it is read, for ``_observe``."""

    ref: str
    tactic: MitreTactic | None = None
    direction: HypothesisKind | None = None
    level: EvidenceLevel = EvidenceLevel.HIGH
    citation_type: CitationType = CitationType.PAYLOAD_PATH
    stance: EvidenceStance = EvidenceStance.SUPPORTS


_observation = _Observation


async def _observe(
    triage: CaseTriageService,
    hypothesis_id: uuid.UUID,
    observation: _Observation,
    *,
    query_id: uuid.UUID | None = None,
    query_row_index: int | None = None,
) -> EvidenceRead:
    """Record the fact and weigh it.

    Without a tactic or direction the fact is weighed against
    ``hypothesis_id``. With one, it is weighed against a root hypothesis of
    that kind and tactic on the same case, opened on first use, since the
    engine reads direction and tactic from the hypothesis.
    """
    hypothesis = await triage._get_hypothesis(hypothesis_id)
    case_id = hypothesis.case_id
    target_id = hypothesis_id
    if observation.tactic is not None or observation.direction is not None:
        kind = observation.direction or HypothesisKind.MALICIOUS
        tactic = observation.tactic or MitreTactic.EXECUTION
        title = f"{kind.value} {tactic.value}"
        existing = [
            h for h in await triage.list_hypotheses(case_id) if h.title == title
        ]
        target_id = (
            existing[0].id
            if existing
            else (
                await triage.create_hypothesis(
                    case_id,
                    HypothesisCreate(title=title, kind=kind, mitre_tactic=tactic),
                    source=HypothesisSource.AGENT,
                )
            ).id
        )
    recorded = await triage.record_fact(
        case_id,
        FactCreate(
            statement="evidence",
            citation=Citation(type=observation.citation_type, ref=observation.ref),
        ),
        query_id=query_id,
        query_row_index=query_row_index,
    )
    return await triage.weigh_fact(
        recorded.fact.id,
        EvidenceCreate(
            hypothesis_id=target_id, stance=observation.stance, level=observation.level
        ),
    )


async def _rule_out(triage: CaseTriageService, hypothesis_id: uuid.UUID) -> None:
    """Test a hypothesis with a query that finds nothing, then refute it."""
    hypothesis = await triage._get_hypothesis(hypothesis_id)
    intent = await triage.record_intent(
        hypothesis.case_id,
        IntentCreate(
            question="Look for it",
            hypothesis_id=hypothesis_id,
            supports_if="A row",
            refutes_if="No row",
        ),
    )
    await triage.record_query(
        hypothesis.case_id,
        title="Look for it",
        sql="select 1 where false",
        hypothesis_id=hypothesis_id,
        intent_id=intent.id,
        records=[],
    )
    await triage.update_hypothesis_status(hypothesis_id, HypothesisStatus.REFUTED)


async def _prove_malicious(triage: CaseTriageService, hypothesis_id: uuid.UUID) -> None:
    """Independent critical evidence in three tactics: malicious from any prior."""
    for ref, tactic in (
        ("$.proof.execution", MitreTactic.EXECUTION),
        ("$.proof.persistence", MitreTactic.PERSISTENCE),
        ("$.proof.exfiltration", MitreTactic.EXFILTRATION),
    ):
        await _observe(
            triage,
            hypothesis_id,
            _observation(ref, tactic=tactic, level=EvidenceLevel.CRITICAL),
        )


async def _verdict_events(session: AsyncSession, case_id: uuid.UUID) -> list[CaseEvent]:
    result = await session.scalars(
        sa.select(CaseEvent)
        .where(
            CaseEvent.case_id == case_id,
            CaseEvent.type == CaseEventType.VERDICT_CHANGED,
        )
        .order_by(CaseEvent.created_at)
    )
    return list(result.all())


# === Pure helpers ===


def test_extract_entities_finds_marked_and_typed_values() -> None:
    text = (
        "Login for User: Alice from 10.0.0.5 and 2001:db8::1 on host=WEB-01. "
        "Mail from Bob@Example.com dropped "
        "D41D8CD98F00B204E9800998ECF8427E. Version 1.2.3.4.5 is not an address."
    )
    assert extract_entities(text) == [
        "10.0.0.5",
        "2001:db8::1",
        "d41d8cd98f00b204e9800998ecf8427e",
        "bob@example.com",
        "alice",
        "web-01",
    ]


def test_parent_technique_drops_the_sub_technique() -> None:
    assert parent_technique("T1059.001") == "T1059"
    assert parent_technique("t1059") == "T1059"
    assert parent_technique(None) is None


def test_citation_key_is_normalized_and_bounded() -> None:
    assert (
        citation_key(CitationType.PAYLOAD_PATH, "  $.Alert.User  Name ")
        == "payload_path:$.alert.user name"
    )
    long_key = citation_key(CitationType.QUERY_RESULT, "x" * 2000)
    assert len(long_key) <= 512
    assert long_key == citation_key(CitationType.QUERY_RESULT, "X" * 2000)


@pytest.mark.parametrize(
    ("numerator", "denominator", "expected"),
    [(1, 3, 3333), (2, 3, 6667), (0, 5, 0), (5, 5, 10_000), (1, 0, None)],
)
def test_ratio_bps(numerator: int, denominator: int, expected: int | None) -> None:
    assert ratio_bps(numerator, denominator) == expected


# === Settings ===


async def test_settings_default_when_nothing_is_saved(
    settings: CaseTriageSettingsService,
) -> None:
    read = await settings.get_settings()

    assert read.agent_preset_id is None
    assert read.require_payload is False
    assert read.retriage_on_payload_change is True
    assert read.severity_priors_bps == DEFAULT_SEVERITY_PRIORS_BPS
    assert read.auto_close_rules == []


async def test_settings_update_upserts_and_merges_priors(
    session: AsyncSession, svc_role: Role, settings: CaseTriageSettingsService
) -> None:
    assert svc_role.workspace_id is not None
    preset = await _preset(session, svc_role.workspace_id)

    await settings.update_settings(
        CaseTriageSettingsUpdate(
            agent_preset_id=preset.id,
            severity_priors_bps={CaseSeverity.HIGH: 4000},
        )
    )
    read = await settings.update_settings(
        CaseTriageSettingsUpdate(
            require_payload=True,
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=9500)
            ],
        )
    )

    assert read.agent_preset_id == preset.id
    assert read.require_payload is True
    assert read.severity_priors_bps == {
        **DEFAULT_SEVERITY_PRIORS_BPS,
        CaseSeverity.HIGH: 4000,
    }
    assert read.auto_close_rules == [
        AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=9500)
    ]
    assert await settings.get_settings() == read

    cleared = await settings.update_settings(
        CaseTriageSettingsUpdate(agent_preset_id=None)
    )
    assert cleared.agent_preset_id is None
    assert cleared.require_payload is True


async def test_settings_reject_a_preset_from_another_workspace(
    session: AsyncSession,
    svc_workspace: Workspace,
    settings: CaseTriageSettingsService,
) -> None:
    other = Workspace(
        name="other-workspace", organization_id=svc_workspace.organization_id
    )
    session.add(other)
    await session.commit()
    preset = await _preset(session, other.id)

    with pytest.raises(TracecatValidationError, match="not found in this workspace"):
        await settings.update_settings(
            CaseTriageSettingsUpdate(agent_preset_id=preset.id)
        )


async def test_settings_update_needs_workspace_update_scope(
    session: AsyncSession, svc_role: Role
) -> None:
    reader = svc_role.model_copy(update={"scopes": frozenset({"workspace:read"})})
    service = CaseTriageSettingsService(session=session, role=reader)

    assert (await service.get_settings()).require_payload is False
    with pytest.raises(ScopeDeniedError):
        await service.update_settings(CaseTriageSettingsUpdate(require_payload=True))


# === Require payload ===


async def test_require_payload_is_off_by_default(cases: CasesService) -> None:
    case = await _case(cases)
    assert case.payload is None


@pytest.mark.parametrize("payload", [None, {}])
async def test_require_payload_rejects_a_case_without_one(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    payload: dict[str, Any] | None,
) -> None:
    await settings.update_settings(CaseTriageSettingsUpdate(require_payload=True))

    with pytest.raises(TracecatValidationError, match="requires a payload"):
        await _case(cases, payload=payload)

    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Case)
        .where(Case.workspace_id == svc_role.workspace_id)
    )
    assert count == 0


async def test_require_payload_applies_to_sub_cases(
    cases: CasesService, settings: CaseTriageSettingsService
) -> None:
    parent = await _case(cases, payload={"alert": 1})
    parent_id = parent.id
    await settings.update_settings(CaseTriageSettingsUpdate(require_payload=True))

    with pytest.raises(TracecatValidationError, match="requires a payload"):
        await _case(cases, parent_id=parent_id)

    sub_case = await _case(cases, parent_id=parent_id, payload={"alert": 2})
    assert sub_case.parent_id == parent_id


def _importer(
    session: AsyncSession, role: Role, rows: list[dict[str, Any]], *, dry_run: bool
) -> CaseImporter:
    async def progress(stage: str, cases: int) -> None:
        return None

    reader = SimpleNamespace(
        manifest=SimpleNamespace(source_workspace_id=uuid.uuid4()),
        read=lambda name, batch_size=0: iter([rows]),
    )
    return CaseImporter(
        session,
        role,
        reader=cast(BundleReader, reader),
        job_id=uuid.uuid4(),
        params=CaseImportJobCreate.model_validate(
            {"upload_id": uuid.uuid4(), "dry_run": dry_run}
        ),
        progress=progress,
    )


@pytest.mark.parametrize("dry_run", [True, False])
async def test_require_payload_applies_to_case_import(
    session: AsyncSession,
    svc_role: Role,
    settings: CaseTriageSettingsService,
    dry_run: bool,
) -> None:
    await settings.update_settings(CaseTriageSettingsUpdate(require_payload=True))
    report = CaseImportReport.model_validate(
        {
            "dry_run": dry_run,
            "source_workspace_id": uuid.uuid4(),
            "source_exported_at": datetime.now(UTC),
            "cases_in_bundle": 1,
            "rows": {},
        }
    )
    importer = _importer(
        session, svc_role, [{"id": uuid.uuid4(), "payload": None}], dry_run=dry_run
    )

    with pytest.raises(BundleError) as exc_info:
        await importer._import_cases(report)
    assert str(exc_info.value) == PAYLOAD_REQUIRED_MESSAGE


# === Enqueue ===


async def test_no_triage_is_queued_without_a_preset(
    session: AsyncSession,
    cases: CasesService,
    triage: CaseTriageService,
    dispatched: list[tuple[uuid.UUID, str]],
) -> None:
    case = await _case(cases)

    assert await triage.enqueue(case.id, TriageTrigger.ANALYST_HYPOTHESIS) is False
    assert dispatched == []
    assert await triage.get_triage(case.id) is None


async def test_analyst_hypothesis_reports_whether_triage_was_queued(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
    dispatched: list[tuple[uuid.UUID, str]],
) -> None:
    case = await _case(cases)
    params = HypothesisCreate(title="Credential theft", kind=HypothesisKind.MALICIOUS)

    without_preset = await triage.create_hypothesis(
        case.id,
        params,
        source=HypothesisSource.ANALYST,
        enqueue_trigger=TriageTrigger.ANALYST_HYPOTHESIS,
    )
    assert without_preset.triage_queued is False
    assert dispatched == []
    assert await triage.get_triage(case.id) is None

    assert svc_role.workspace_id is not None
    preset = await _preset(session, svc_role.workspace_id)
    await settings.update_settings(CaseTriageSettingsUpdate(agent_preset_id=preset.id))

    with_preset = await triage.create_hypothesis(
        case.id,
        params,
        source=HypothesisSource.ANALYST,
        enqueue_trigger=TriageTrigger.ANALYST_HYPOTHESIS,
    )
    assert with_preset.triage_queued is True
    assert dispatched == [(case.id, "analyst_hypothesis")]

    # Nothing was asked for, so nothing is queued.
    not_requested = await triage.create_hypothesis(
        case.id, params, source=HypothesisSource.AGENT
    )
    assert not_requested.triage_queued is False
    assert len(dispatched) == 1


async def test_case_create_and_payload_change_queue_triage(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
    dispatched: list[tuple[uuid.UUID, str]],
) -> None:
    assert svc_role.workspace_id is not None
    preset = await _preset(session, svc_role.workspace_id)
    await settings.update_settings(CaseTriageSettingsUpdate(agent_preset_id=preset.id))

    case = await _case(cases, payload={"alert": 1})
    read = await triage.get_triage(case.id)
    assert read is not None
    assert read.status == TriageStatus.PENDING
    assert read.trigger == TriageTrigger.CASE_CREATED
    assert read.agent_preset_id == preset.id

    await cases.update_case(case, CaseUpdate(payload={"alert": 2}))
    read = await triage.get_triage(case.id)
    assert read is not None
    assert read.trigger == TriageTrigger.PAYLOAD_CHANGED

    await settings.update_settings(
        CaseTriageSettingsUpdate(retriage_on_payload_change=False)
    )
    await cases.update_case(case, CaseUpdate(payload={"alert": 3}))
    await cases.update_case(case, CaseUpdate(summary="Renamed"))

    rows = await session.scalars(
        sa.select(CaseTriage).where(CaseTriage.case_id == case.id)
    )
    assert len(rows.all()) == 1
    assert dispatched == [
        (case.id, "case_created"),
        (case.id, "payload_changed"),
    ]


# === Hypotheses and observations ===


async def test_hypothesis_depth_parent_and_card_are_checked(
    cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    other_case = await _case(cases)
    root = await triage.create_hypothesis(
        case.id,
        _hypothesis("Root for user: alice", statement="Seen from 10.1.2.3"),
        source=HypothesisSource.AGENT,
    )
    assert root.depth == 0
    assert root.status == HypothesisStatus.OPEN
    assert root.entities == ["10.1.2.3", "alice"]

    parent_id = root.id
    for depth in (1, 2):
        child = await triage.create_hypothesis(
            case.id, _hypothesis(parent_id=parent_id), source=HypothesisSource.AGENT
        )
        assert child.depth == depth
        parent_id = child.id

    with pytest.raises(TracecatValidationError, match="at most 3 levels"):
        await triage.create_hypothesis(
            case.id, _hypothesis(parent_id=parent_id), source=HypothesisSource.AGENT
        )
    with pytest.raises(TracecatValidationError, match="not found on this case"):
        await triage.create_hypothesis(
            other_case.id,
            _hypothesis(parent_id=root.id),
            source=HypothesisSource.AGENT,
        )
    with pytest.raises(TracecatValidationError, match="Hypothesis card"):
        await triage.create_hypothesis(
            case.id, _hypothesis(card_id=uuid.uuid4()), source=HypothesisSource.AGENT
        )
    with pytest.raises(TracecatNotFoundError):
        await triage.create_hypothesis(
            uuid.uuid4(), _hypothesis(), source=HypothesisSource.AGENT
        )

    updated = await triage.update_hypothesis_status(root.id, HypothesisStatus.SUPPORTED)
    assert updated.status == HypothesisStatus.SUPPORTED
    listed = await triage.list_hypotheses(case.id)
    assert len(listed) == 3
    assert [h.status for h in listed if h.id == root.id] == [HypothesisStatus.SUPPORTED]


async def test_recompute_persists_the_score_and_writes_the_verdict(
    session: AsyncSession,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    case = await _case(cases, severity=CaseSeverity.HIGH)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await _prove_malicious(triage, hypothesis.id)

    read = await triage.recompute(case.id)

    assert read.prior_bps == DEFAULT_SEVERITY_PRIORS_BPS[CaseSeverity.HIGH]
    assert read.posterior_bps is not None and read.posterior_bps >= 9900
    assert read.confidence_bps == read.posterior_bps
    assert read.engine_verdict == CaseVerdict.TRUE_POSITIVE
    assert read.engine_version == ENGINE_VERSION
    assert read.auto_closed is False

    await session.refresh(case)
    assert case.verdict == CaseVerdict.TRUE_POSITIVE
    events = await _verdict_events(session, case.id)
    assert [event.data["new"] for event in events] == ["true_positive"]
    actor = await session.scalar(
        sa.select(ChangeSet.actor_type).where(ChangeSet.id == events[0].change_set_id)
    )
    assert actor == ChangeActorType.SERVICE_ACCOUNT

    # Scoring again changes nothing, so no second event is recorded.
    await triage.recompute(case.id)
    assert len(await _verdict_events(session, case.id)) == 1


async def test_recompute_uses_the_workspace_prior(
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(severity_priors_bps={CaseSeverity.MEDIUM: 4200})
    )
    case = await _case(cases)

    read = await triage.recompute(case.id)

    assert read.prior_bps == 4200
    assert read.posterior_bps == 4200


async def test_same_citation_and_same_tactic_count_once(
    cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    strong = await _observe(
        triage, hypothesis.id, _observation("$.cmdline", level=EvidenceLevel.CRITICAL)
    )
    duplicate = await _observe(
        triage,
        hypothesis.id,
        _observation(
            "  $.CmdLine ", level=EvidenceLevel.LOW, tactic=MitreTactic.PERSISTENCE
        ),
    )
    same_tactic = await _observe(
        triage, hypothesis.id, _observation("$.parent", level=EvidenceLevel.MEDIUM)
    )
    other_tactic = await _observe(
        triage,
        hypothesis.id,
        _observation("$.registry", tactic=MitreTactic.STEALTH),
    )

    read = await triage.recompute(case.id)

    counted = {
        evidence_row.id: evidence_row.counted
        for hypothesis in read.hypotheses
        for evidence_row in hypothesis.evidence
    }
    # The duplicate citation is the same fact, read under a second hypothesis.
    assert duplicate.fact_id == strong.fact_id
    assert len(read.facts) == 3
    assert counted == {
        strong.id: True,
        duplicate.id: False,
        same_tactic.id: False,
        other_tactic.id: True,
    }


async def test_unlinked_row_stops_counting(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    case = await _case(cases)
    tables = TablesService(session=session, role=svc_role)
    table = await tables.create_table(TableCreate(name=f"t_{uuid.uuid4().hex[:8]}"))
    await tables.create_column(
        table, TableColumnCreate(name="value", type=SqlType.TEXT)
    )
    rows = CaseTableRowsService(session=session, role=svc_role)
    link = await rows.insert_row_to_case(
        case=case,
        params=CaseTableRowInsertCreate(
            table_id=table.id, row=TableRowInsert(data={"value": "x"})
        ),
    )
    link_id = link.id
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )

    with pytest.raises(TracecatValidationError, match="not linked"):
        await _observe(
            triage,
            hypothesis.id,
            _observation(str(uuid.uuid4()), citation_type=CitationType.LINKED_ROW),
        )
    observation = await _observe(
        triage,
        hypothesis.id,
        _observation(
            str(link_id).upper(),
            citation_type=CitationType.LINKED_ROW,
            level=EvidenceLevel.CRITICAL,
        ),
    )
    assert observation.fact.citation.ref == str(link_id)
    scored = await triage.recompute(case.id)
    assert scored.posterior_bps is not None and scored.prior_bps is not None
    assert scored.posterior_bps > scored.prior_bps

    await session.execute(
        sa.text("DELETE FROM case_table_row WHERE id = :id"), {"id": link_id}
    )
    await session.commit()
    read = await triage.recompute(case.id)

    stored = read.hypotheses[0].evidence[0]
    assert stored.fact.cited is False
    assert stored.counted is False
    assert [fact.cited for fact in read.facts] == [False]
    assert read.posterior_bps == read.prior_bps


async def test_auto_close_when_a_rule_matches(
    session: AsyncSession,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=9000),
                AutoCloseRule(
                    verdict=CaseVerdict.TRUE_POSITIVE, min_confidence_bps=10_000
                ),
            ]
        )
    )
    malicious = await _case(cases)
    benign = await _case(cases)
    hypothesis = await triage.create_hypothesis(
        malicious.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await _prove_malicious(triage, hypothesis.id)
    hypothesis = await triage.create_hypothesis(
        benign.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await _observe(
        triage,
        hypothesis.id,
        _observation(
            "$.a",
            direction=HypothesisKind.BENIGN,
            level=EvidenceLevel.CRITICAL,
        ),
    )
    await _rule_out(triage, hypothesis.id)

    # Confidence is below the rule's minimum, so the case stays open.
    read = await triage.recompute(malicious.id)
    assert read.engine_verdict == CaseVerdict.TRUE_POSITIVE
    assert read.auto_closed is False
    await session.refresh(malicious)
    assert malicious.status == CaseStatus.NEW

    read = await triage.recompute(benign.id)
    assert read.engine_verdict == CaseVerdict.BENIGN
    assert read.auto_closed is True
    await session.refresh(benign)
    assert benign.status == CaseStatus.CLOSED
    assert benign.verdict == CaseVerdict.BENIGN
    closed = await session.scalars(
        sa.select(CaseEvent).where(
            CaseEvent.case_id == benign.id, CaseEvent.type == CaseEventType.CASE_CLOSED
        )
    )
    assert len(closed.all()) == 1


async def test_undecided_verdict_has_no_confidence_and_never_auto_closes(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.UNKNOWN, min_confidence_bps=0),
                AutoCloseRule(verdict=CaseVerdict.SUSPICIOUS, min_confidence_bps=0),
            ]
        )
    )
    unknown = await _case(cases)
    suspicious = await _case(cases)
    hypothesis = await triage.create_hypothesis(
        suspicious.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    # Two tactics, critical and high: the posterior lands between 50% and 90%.
    await _observe(
        triage, hypothesis.id, _observation("$.a", level=EvidenceLevel.CRITICAL)
    )
    await _observe(
        triage,
        hypothesis.id,
        _observation("$.b", level=EvidenceLevel.HIGH, tactic=MitreTactic.DISCOVERY),
    )

    for case, verdict in (
        (unknown, CaseVerdict.UNKNOWN),
        (suspicious, CaseVerdict.SUSPICIOUS),
    ):
        read = await triage.recompute(case.id)
        assert read.engine_verdict == verdict
        assert read.posterior_bps is not None
        assert read.confidence_bps is None
        assert read.auto_closed is False
        await session.refresh(case)
        assert case.status == CaseStatus.NEW

    metrics = TriageMetricsService(session=session, role=svc_role)
    evals = await metrics.get_eval_metrics()
    assert evals.triaged == 2
    assert evals.mean_confidence_bps is None
    rows = await metrics.list_eval_rows(PageParams(limit=10))
    assert [row.confidence_bps for row in rows.items] == [None, None]

    decided = await _scored(cases, triage, malicious=True)
    decided_read = await triage.get_triage(decided.id)
    assert decided_read is not None
    assert decided_read.confidence_bps == decided_read.posterior_bps
    evals = await metrics.get_eval_metrics()
    assert evals.triaged == 3
    # Only the decided case has a confidence to average.
    assert evals.mean_confidence_bps == decided_read.confidence_bps
    assert [b.mean_confidence_bps for b in evals.series] == [
        decided_read.confidence_bps
    ]


async def test_analyst_verdict_is_not_overwritten(
    session: AsyncSession,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=0)
            ]
        )
    )
    case = await _case(cases)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await _prove_malicious(triage, hypothesis.id)
    await triage.recompute(case.id)
    await session.refresh(case)

    await cases.update_case(case, CaseUpdate(verdict=CaseVerdict.FALSE_POSITIVE))
    await _observe(
        triage,
        hypothesis.id,
        _observation(
            "$.b",
            direction=HypothesisKind.BENIGN,
            level=EvidenceLevel.CRITICAL,
            tactic=MitreTactic.DISCOVERY,
        ),
    )
    read = await triage.recompute(case.id)

    assert read.engine_verdict != CaseVerdict.TRUE_POSITIVE
    assert read.auto_closed is False
    await session.refresh(case)
    assert case.verdict == CaseVerdict.FALSE_POSITIVE
    assert case.status == CaseStatus.NEW
    assert len(await _verdict_events(session, case.id)) == 2


async def test_recompute_needs_case_update_scope(
    session: AsyncSession, svc_role: Role, cases: CasesService
) -> None:
    case = await _case(cases)
    reader = svc_role.model_copy(update={"scopes": frozenset({"case:read"})})
    service = CaseTriageService(session=session, role=reader)

    assert await service.list_hypotheses(case.id) == []
    with pytest.raises(ScopeDeniedError):
        await service.recompute(case.id)
    with pytest.raises(ScopeDeniedError):
        await service.create_hypothesis(
            case.id, _hypothesis(), source=HypothesisSource.ANALYST
        )


# === Past hypotheses ===


async def test_search_past_hypotheses_by_entity_text_and_time(
    session: AsyncSession,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    current = await _case(cases)
    old_case = await _case(cases)
    recent_case = await _case(cases)
    own = await triage.create_hypothesis(
        current.id,
        _hypothesis("Beaconing from 10.9.8.7"),
        source=HypothesisSource.AGENT,
    )
    old = await triage.create_hypothesis(
        old_case.id,
        _hypothesis("Beaconing from 10.9.8.7", statement="host: db-01"),
        source=HypothesisSource.AGENT,
    )
    recent = await triage.create_hypothesis(
        recent_case.id,
        _hypothesis("Password spraying against the VPN gateway"),
        source=HypothesisSource.AGENT,
    )
    now = datetime.now(UTC)
    await session.execute(
        sa.update(CaseHypothesis)
        .where(CaseHypothesis.id == old.id)
        .values(created_at=now - timedelta(days=90))
    )
    await session.commit()

    by_entity = await triage.search_past_hypotheses(
        entities=[" 10.9.8.7 ", "DB-01", "unrelated"], exclude_case_id=current.id
    )
    assert [hit.hypothesis.id for hit in by_entity] == [old.id]
    assert by_entity[0].matched_entities == ["10.9.8.7", "db-01"]
    assert by_entity[0].case_id == old_case.id
    assert by_entity[0].case_short_id == old_case.short_id
    assert by_entity[0].analyst_overrode_verdict is False

    included = await triage.search_past_hypotheses(entities=["10.9.8.7"])
    assert {hit.hypothesis.id for hit in included} == {own.id, old.id}

    by_text = await triage.search_past_hypotheses(query="password spraying")
    assert [hit.hypothesis.id for hit in by_text] == [recent.id]

    either = await triage.search_past_hypotheses(
        entities=["10.9.8.7"], query="vpn", exclude_case_id=current.id
    )
    assert [hit.hypothesis.id for hit in either] == [recent.id, old.id]

    since = await triage.search_past_hypotheses(
        entities=["10.9.8.7"],
        query="vpn",
        since=now - timedelta(days=30),
        exclude_case_id=current.id,
    )
    assert [hit.hypothesis.id for hit in since] == [recent.id]
    until = await triage.search_past_hypotheses(
        entities=["10.9.8.7"],
        query="vpn",
        until=now - timedelta(days=30),
        exclude_case_id=current.id,
    )
    assert [hit.hypothesis.id for hit in until] == [old.id]

    assert await triage.search_past_hypotheses() == []
    assert (
        len(await triage.search_past_hypotheses(query="vpn OR beaconing", limit=1)) == 1
    )


async def test_search_reports_an_analyst_override(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await triage.create_hypothesis(
        case.id, _hypothesis("Exfiltration to 10.4.4.4"), source=HypothesisSource.AGENT
    )
    await triage.recompute(case.id)
    await session.refresh(case)
    await cases.update_case(case, CaseUpdate(verdict=CaseVerdict.TRUE_POSITIVE))

    hits = await triage.search_past_hypotheses(entities=["10.4.4.4"])

    assert hits[0].analyst_overrode_verdict is True
    assert hits[0].case_verdict == CaseVerdict.TRUE_POSITIVE


# === Funnel and evals ===


async def _scored(
    cases: CasesService,
    triage: CaseTriageService,
    *,
    malicious: bool | None,
    final: CaseVerdict | None = None,
    close: bool = False,
    severity: CaseSeverity = CaseSeverity.MEDIUM,
) -> Case:
    """A case the engine scored, then optionally overridden and closed by an analyst."""
    case = await _case(cases, severity=severity)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    if malicious is True:
        await _prove_malicious(triage, hypothesis.id)
    elif malicious is False:
        await _observe(
            triage,
            hypothesis.id,
            _observation(
                "$.a",
                direction=HypothesisKind.BENIGN,
                level=EvidenceLevel.CRITICAL,
            ),
        )
        await _rule_out(triage, hypothesis.id)
    await triage.recompute(case.id)
    await cases.session.refresh(case)
    if final is not None:
        await cases.update_case(case, CaseUpdate(verdict=final))
    if close:
        await cases.update_case(case, CaseUpdate(status=CaseStatus.CLOSED))
    return case


async def test_funnel_and_eval_metrics(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    metrics = TriageMetricsService(session=session, role=svc_role)
    empty = await metrics.get_eval_metrics()
    assert empty.triaged == 0
    assert empty.accuracy_bps is None
    assert empty.precision_bps is None
    assert empty.recall_bps is None
    assert empty.override_rate_bps is None
    assert empty.auto_close_rate_bps is None
    assert empty.mean_confidence_bps is None

    untriaged = await _case(cases)
    confirmed = await _scored(cases, triage, malicious=True, close=True)
    false_alarm = await _scored(
        cases, triage, malicious=True, final=CaseVerdict.FALSE_POSITIVE
    )
    missed = await _scored(
        cases, triage, malicious=False, final=CaseVerdict.TRUE_POSITIVE
    )
    undecided = await _scored(cases, triage, malicious=None, severity=CaseSeverity.HIGH)
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=9000)
            ]
        )
    )
    auto_closed = await _scored(cases, triage, malicious=False)

    async def listed(filters: TriageEvalFilters) -> set[uuid.UUID]:
        page = await metrics.list_eval_rows(PageParams(limit=50), filters=filters)
        assert page.total == len(page.items)
        return {row.case_id for row in page.items}

    everything = {confirmed.id, false_alarm.id, missed.id, undecided.id, auto_closed.id}
    assert untriaged.id not in everything
    assert await listed(TriageEvalFilters()) == everything
    assert await listed(
        TriageEvalFilters(engine_verdict=(CaseVerdict.TRUE_POSITIVE,))
    ) == {confirmed.id, false_alarm.id}
    assert await listed(
        TriageEvalFilters(final_verdict=(CaseVerdict.FALSE_POSITIVE,))
    ) == {false_alarm.id}
    assert await listed(TriageEvalFilters(outcome=(TriageEvalOutcome.CORRECT,))) == {
        confirmed.id
    }
    assert await listed(TriageEvalFilters(outcome=(TriageEvalOutcome.INCORRECT,))) == {
        false_alarm.id,
        missed.id,
    }
    assert await listed(TriageEvalFilters(outcome=(TriageEvalOutcome.OVERRIDDEN,))) == {
        false_alarm.id,
        missed.id,
    }
    assert await listed(
        TriageEvalFilters(outcome=(TriageEvalOutcome.NOT_REVIEWED,))
    ) == {undecided.id, auto_closed.id}
    assert await listed(
        TriageEvalFilters(
            outcome=(TriageEvalOutcome.CORRECT, TriageEvalOutcome.NOT_REVIEWED)
        )
    ) == {confirmed.id, undecided.id, auto_closed.id}
    assert await listed(TriageEvalFilters(severity=(CaseSeverity.HIGH,))) == {
        undecided.id
    }
    assert await listed(TriageEvalFilters(auto_closed=True)) == {auto_closed.id}
    assert await listed(TriageEvalFilters(auto_closed=False)) == everything - {
        auto_closed.id
    }
    assert (
        await listed(TriageEvalFilters(status=(TriageStatus.COMPLETED,)))
        | await listed(
            TriageEvalFilters(
                status=(TriageStatus.PENDING, TriageStatus.RUNNING, TriageStatus.FAILED)
            )
        )
        == everything
    )
    assert await listed(TriageEvalFilters(search=missed.short_id)) == {missed.id}
    assert await listed(TriageEvalFilters(search="no such case title")) == set()
    assert confirmed.id in await listed(
        TriageEvalFilters(
            search=confirmed.summary.upper(),
            engine_verdict=(CaseVerdict.TRUE_POSITIVE,),
        )
    )
    first = await metrics.list_eval_rows(PageParams(limit=2))
    assert len(first.items) == 2
    assert first.total == 5
    assert first.next_cursor is not None

    funnel = await metrics.get_funnel()
    assert funnel.model_dump() == {
        "cases": 6,
        "triaged": 5,
        # The undecided case has an engine verdict of unknown, so it is not counted.
        "verdict_by_agent": 4,
        "auto_closed": 1,
        "verdict_upheld": 1,
    }

    evals = await metrics.get_eval_metrics()
    assert evals.triaged == 5
    assert evals.reviewed == 3
    assert evals.overridden == 2
    assert evals.accuracy_bps == 3333
    assert evals.precision_bps == 5000
    assert evals.recall_bps == 5000
    assert evals.override_rate_bps == 4000
    assert evals.auto_close_rate_bps == 2000
    assert evals.mean_confidence_bps is not None
    assert evals.agent_verdict == 4
    assert evals.agent_verdict_upheld == 2
    assert evals.agent_verdict_overridden == 2
    assert evals.no_agent_verdict == 1
    assert evals.agent_verdict_rate_bps == 8000
    assert evals.agent_verdict_override_rate_bps == 5000
    assert evals.median_time_to_verdict_seconds is None
    assert evals.previous is None
    assert [bucket.triaged for bucket in evals.series] == [5]

    page = await metrics.list_eval_rows(PageParams(limit=2))
    assert [row.case_id for row in page.items] == [auto_closed.id, undecided.id]
    assert page.next_cursor is not None
    rest = await metrics.list_eval_rows(PageParams(limit=10, cursor=page.next_cursor))
    assert [row.case_id for row in rest.items] == [
        missed.id,
        false_alarm.id,
        confirmed.id,
    ]
    assert untriaged.id not in {row.case_id for row in (*page.items, *rest.items)}
    row = rest.items[0]
    assert row.engine_verdict == CaseVerdict.BENIGN
    assert row.final_verdict == CaseVerdict.TRUE_POSITIVE
    assert row.overridden is True
    assert row.overridden_by == svc_role.user_id
    assert row.overridden_at is not None
    # The opened hypothesis and the benign one its fact supports.
    assert row.hypothesis_count == 2
    assert row.fact_count == 1
    assert rest.items[2].overridden is False
    assert page.items[0].auto_closed is True

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    assert (await metrics.get_funnel(start=tomorrow)).cases == 0
    assert (await metrics.get_eval_metrics(end=tomorrow)).triaged == 5
    later = await metrics.list_eval_rows(PageParams(limit=10), start=tomorrow)
    assert later.items == []

    facts = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CaseFact)
        .where(CaseFact.workspace_id == svc_role.workspace_id)
    )
    assert facts == 8


async def _engine_called(
    session: AsyncSession, case: Case, verdict: CaseVerdict
) -> None:
    await session.execute(
        sa.update(CaseTriage)
        .where(CaseTriage.case_id == case.id)
        .values(engine_verdict=verdict.value)
    )
    await session.commit()


async def test_eval_escalation_metrics_count_suspicious_and_match_the_eval_script(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    metrics = TriageMetricsService(session=session, role=svc_role)
    empty = await metrics.get_eval_metrics()
    assert (empty.escalated, empty.escalated_benign) == (0, 0)
    assert empty.escalation_recall_bps is None
    assert empty.escalation_precision_bps is None
    assert empty.escalated_benign_bps is None

    # Engine true positive, confirmed on close.
    await _scored(cases, triage, malicious=True, close=True)
    # Engine suspicious, an analyst made it a true positive: escalated, yet
    # not a strict true-positive call.
    suspicious_hit = await _scored(
        cases, triage, malicious=None, final=CaseVerdict.TRUE_POSITIVE
    )
    await _engine_called(session, suspicious_hit, CaseVerdict.SUSPICIOUS)
    # Engine suspicious, finally benign: a benign case escalated.
    suspicious_benign = await _scored(
        cases, triage, malicious=None, final=CaseVerdict.BENIGN
    )
    await _engine_called(session, suspicious_benign, CaseVerdict.SUSPICIOUS)
    # Engine benign, confirmed on close.
    await _scored(cases, triage, malicious=False, close=True)
    # Engine benign, finally a true positive: missed either way.
    await _scored(cases, triage, malicious=False, final=CaseVerdict.TRUE_POSITIVE)
    # Engine suspicious but nobody reviewed it: no ground truth, not counted.
    unreviewed = await _scored(cases, triage, malicious=None)
    await _engine_called(session, unreviewed, CaseVerdict.SUSPICIOUS)

    evals = await metrics.get_eval_metrics()
    assert (evals.triaged, evals.reviewed) == (6, 5)
    assert evals.escalated == 3
    assert evals.escalated_malicious == 2
    assert evals.escalated_benign == 1
    assert evals.escalation_recall_bps == 6667
    assert evals.escalation_precision_bps == 6667
    assert evals.escalated_benign_bps == 5000
    # The strict figures count only the true-positive verdict.
    assert evals.recall_bps == 3333
    assert evals.precision_bps == 10_000
    [bucket] = evals.series
    assert bucket.escalation_recall_bps == 6667
    assert bucket.escalated_benign == 1

    # The seed/eval script scores the same reviewed cases the same way.
    page = await metrics.list_eval_rows(
        PageParams(limit=50),
        filters=TriageEvalFilters(
            outcome=(TriageEvalOutcome.CORRECT, TriageEvalOutcome.INCORRECT)
        ),
    )
    truths: list[GroundTruth] = []
    results: dict[str, CaseResult] = {}
    for row in page.items:
        assert row.final_verdict is not None
        key = str(row.case_id)
        truths.append(
            GroundTruth(
                key=key,
                scenario_id=key,
                archetype="reviewed",
                label=row.final_verdict.value,
                expected_verdict=row.final_verdict,
                acceptable_verdicts=[row.final_verdict],
                tactic_id="TA0003",
            )
        )
        results[key] = CaseResult(
            key=key, verdict=row.engine_verdict, status=TriageStatus.COMPLETED
        )
    report = evaluate_seeded(truths, results)
    assert report.escalated == evals.escalated
    assert report.escalated_malicious == evals.escalated_malicious
    assert report.escalated_benign == evals.escalated_benign
    assert report.escalation_recall_bps == evals.escalation_recall_bps
    assert report.escalation_precision_bps == evals.escalation_precision_bps
    assert report.escalated_benign_bps == evals.escalated_benign_bps
    assert report.recall_bps == evals.recall_bps


async def test_eval_series_previous_period_and_time_to_verdict(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    metrics = TriageMetricsService(session=session, role=svc_role)
    today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    # (days ago, seconds from the first run's start to the first score)
    plan = [(0, 60), (0, 180), (2, 30), (2, None), (9, 600)]
    for days_ago, seconds in plan:
        case = await _scored(cases, triage, malicious=True, close=True)
        created_at = today - timedelta(days=days_ago)
        await session.execute(
            sa.update(Case).where(Case.id == case.id).values(created_at=created_at)
        )
        scored_at = sa.select(CaseTriage.first_scored_at).where(
            CaseTriage.case_id == case.id
        )
        await session.execute(
            sa.update(CaseTriage)
            .where(CaseTriage.case_id == case.id)
            .values(
                first_started_at=None
                if seconds is None
                else scored_at.scalar_subquery() - timedelta(seconds=seconds)
            )
        )
    await session.commit()

    end = today + timedelta(days=1)
    evals = await metrics.get_eval_metrics(start=end - timedelta(days=7), end=end)

    assert evals.triaged == 4
    assert evals.accuracy_bps == 10000
    # Median of 30, 60 and 180; the case without a first run is left out.
    assert evals.median_time_to_verdict_seconds == 60
    assert [(b.day, b.triaged) for b in evals.series] == [
        ((today - timedelta(days=2)).date(), 2),
        (today.date(), 2),
    ]
    assert [b.median_time_to_verdict_seconds for b in evals.series] == [30, 120]
    assert evals.previous is not None
    assert evals.previous.triaged == 1
    assert evals.previous.median_time_to_verdict_seconds == 600

    rows = await metrics.list_eval_rows(PageParams(limit=10))
    seconds_by_row = [row.time_to_verdict_seconds for row in rows.items]
    assert seconds_by_row.count(None) == 1
    assert sorted(s for s in seconds_by_row if s is not None) == [30, 60, 180, 600]


async def test_verdict_set_before_triage_is_not_an_override(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    case = await _case(cases)
    await cases.update_case(case, CaseUpdate(verdict=CaseVerdict.UNKNOWN))
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )

    # The engine agrees, so it records no verdict change of its own.
    await triage.recompute(case.id)
    assert len(await _verdict_events(session, case.id)) == 1
    metrics = TriageMetricsService(session=session, role=svc_role)
    assert (await metrics.get_eval_metrics()).overridden == 0

    await _prove_malicious(triage, hypothesis.id)
    await triage.recompute(case.id)

    await session.refresh(case)
    assert case.verdict == CaseVerdict.TRUE_POSITIVE


async def test_first_scored_at_is_set_once(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )

    async def first_scored_at() -> datetime | None:
        return await session.scalar(
            sa.select(CaseTriage.first_scored_at)
            .where(CaseTriage.case_id == case.id)
            .execution_options(populate_existing=True)
        )

    await triage.recompute(case.id)
    first = await first_scored_at()
    assert first is not None

    await triage.recompute(case.id)
    assert await first_scored_at() == first


async def test_triage_read_reports_time_to_verdict(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await triage.recompute(case.id)
    read = await triage.get_triage(case.id)
    assert read is not None
    assert read.time_to_verdict_seconds is None

    row = await session.scalar(
        sa.select(CaseTriage).where(CaseTriage.case_id == case.id)
    )
    assert row is not None
    assert row.first_scored_at is not None
    row.first_started_at = row.first_scored_at - timedelta(seconds=102)
    await session.flush()

    read = await triage.get_triage(case.id)
    assert read is not None
    assert read.time_to_verdict_seconds == 102


async def test_verdict_set_while_triage_is_pending_is_not_an_override(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
    dispatched: list[tuple[uuid.UUID, str]],
) -> None:
    assert svc_role.workspace_id is not None
    preset = await _preset(session, svc_role.workspace_id)
    await settings.update_settings(CaseTriageSettingsUpdate(agent_preset_id=preset.id))
    case = await _case(cases, payload={"alert": 1})
    pending = await session.scalar(
        sa.select(CaseTriage).where(CaseTriage.case_id == case.id)
    )
    assert pending is not None
    assert pending.status == TriageStatus.PENDING.value
    assert pending.first_scored_at is None

    # After the triage row exists, before the engine has scored anything.
    await cases.update_case(case, CaseUpdate(verdict=CaseVerdict.UNKNOWN))
    metrics = TriageMetricsService(session=session, role=svc_role)
    assert (await metrics.get_eval_metrics()).overridden == 0

    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis("Beacon to 10.9.9.9"), source=HypothesisSource.AGENT
    )
    # The engine agrees, so the analyst's change stays the latest one.
    await triage.recompute(case.id)
    assert len(await _verdict_events(session, case.id)) == 1

    assert (await metrics.get_eval_metrics()).overridden == 0
    evals = await metrics.get_eval_metrics()
    assert evals.overridden == 0
    page = await metrics.list_eval_rows(PageParams(limit=10))
    assert [row.overridden for row in page.items] == [False]
    hits = await triage.search_past_hypotheses(entities=["10.9.9.9"])
    assert hits[0].analyst_overrode_verdict is False

    # The pending verdict does not hold: new evidence still moves the verdict.
    await _prove_malicious(triage, hypothesis.id)
    await triage.recompute(case.id)
    await session.refresh(case)
    assert case.verdict == CaseVerdict.TRUE_POSITIVE

    await cases.update_case(case, CaseUpdate(verdict=CaseVerdict.FALSE_POSITIVE))
    assert (await metrics.get_eval_metrics()).overridden == 1


# === Decisive evidence ===


async def test_decisive_evidence_needs_an_enabled_decisive_card(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    triage: CaseTriageService,
) -> None:
    card_service = HypothesisCardService(session=session, role=svc_role)
    card = await card_service.create_card(
        HypothesisCardCreate(slug="known-implant", title="Known implant hash")
    )
    case = await _case(cases, severity=CaseSeverity.HIGH)
    plain = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    carded = await triage.create_hypothesis(
        case.id, _hypothesis("Implant", card_id=card.id), source=HypothesisSource.AGENT
    )
    decisive = _observation("$.hash", level=EvidenceLevel.DECISIVE)

    # No card, then a card that is not decisive.
    for hypothesis in (plain, carded):
        with pytest.raises(TracecatValidationError, match="decisive"):
            await _observe(triage, hypothesis.id, decisive)

    await card_service.update_card(
        card.id, HypothesisCardUpdate(level=EvidenceLevel.DECISIVE, enabled=False)
    )
    with pytest.raises(TracecatValidationError, match="decisive"):
        await _observe(triage, carded.id, decisive)

    await card_service.update_card(card.id, HypothesisCardUpdate(enabled=True))
    with pytest.raises(TracecatValidationError, match="decisive"):
        await _observe(triage, plain.id, decisive)
    await _observe(triage, carded.id, decisive)

    read = await triage.recompute(case.id)
    assert read.prior_bps == 1_000
    assert read.posterior_bps == 9_174
    assert read.engine_verdict == CaseVerdict.TRUE_POSITIVE


# === Stored queries ===


async def _queued(session: AsyncSession, case: Case) -> None:
    session.add(
        CaseTriage(
            workspace_id=case.workspace_id,
            case_id=case.id,
            status=TriageStatus.PENDING.value,
            trigger=TriageTrigger.CASE_CREATED.value,
        )
    )
    await session.commit()


def test_query_result_is_cut_to_the_row_cell_and_size_caps() -> None:
    wide = cap_query_result(
        [
            {"host": "ws-01", "cmd": "x" * (MAX_QUERY_CELL_CHARS + 500)},
            {"host": "ws-02", "extra": {"pid": 4}},
            "bare",
        ]
    )
    assert wide.columns == ["host", "cmd", "extra", "value"]
    assert wide.row_count == 3 and wide.truncated is True
    assert len(wide.rows[0][1]) == MAX_QUERY_CELL_CHARS
    assert wide.rows[1] == ["ws-02", None, {"pid": 4}, None]
    assert wide.rows[2] == [None, None, None, "bare"]

    many = cap_query_result([{"n": index} for index in range(MAX_QUERY_ROWS + 1)])
    assert (len(many.rows), many.row_count) == (MAX_QUERY_ROWS, MAX_QUERY_ROWS + 1)
    assert many.truncated is True

    cell = "y" * (MAX_QUERY_CELL_CHARS - 10)
    heavy = cap_query_result(
        [{"a": cell, "b": cell, "c": cell} for _ in range(MAX_QUERY_ROWS)]
    )
    assert 0 < len(heavy.rows) < MAX_QUERY_ROWS
    assert len(orjson.dumps(heavy.rows)) <= MAX_QUERY_ROWS_BYTES + len(heavy.rows) + 1
    assert heavy.row_count == MAX_QUERY_ROWS and heavy.truncated is True

    small = cap_query_result([{"n": 1}, {"n": 2}])
    assert small.truncated is False and small.rows == [[1], [2]]
    assert cap_query_result([]).columns == []


async def test_queries_are_read_under_their_hypothesis_without_n_plus_one(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await _queued(session, case)
    first = await triage.create_hypothesis(
        case.id, _hypothesis("Credential theft"), source=HypothesisSource.AGENT
    )
    second = await triage.create_hypothesis(
        case.id, _hypothesis("Malware"), source=HypothesisSource.AGENT
    )
    records = [{"host": "ws-01"}, {"host": "ws-02"}, {"host": "ws-03"}]
    older = await triage.record_query(
        case.id,
        title="  Find hosts that beaconed  ",
        sql="select host from dns",
        hypothesis_id=first.id,
        records=records,
        duration_ms=12,
    )
    newer = await triage.record_query(
        case.id,
        title="Check the parent process",
        sql="select * from nope",
        hypothesis_id=first.id,
        error="Binder Error",
    )
    loose = await triage.record_query(case.id, title="Explore", sql="show tables")
    for index in (2, 0, 2):
        await _observe(
            triage,
            second.id,
            _observation(f"qr_{index}", citation_type=CitationType.QUERY_RESULT),
            query_id=older.id,
            query_row_index=index,
        )

    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(str(args[2]))

    event.listen(session.sync_session.bind, "before_cursor_execute", count)
    try:
        read = await triage.get_triage(case.id)
    finally:
        event.remove(session.sync_session.bind, "before_cursor_execute", count)

    assert read is not None
    assert [query.id for query in read.queries] == [loose.id]
    by_title = {hypothesis.title: hypothesis for hypothesis in read.hypotheses}
    queries = by_title["Credential theft"].queries
    assert [query.id for query in queries] == [older.id, newer.id]
    assert queries[0].title == "Find hosts that beaconed"
    assert queries[0].columns == ["host"]
    assert queries[0].rows == [["ws-01"], ["ws-02"], ["ws-03"]]
    assert (queries[0].row_count, queries[0].truncated) == (3, False)
    assert queries[0].cited_row_indexes == [0, 2]
    assert queries[0].duration_ms == 12
    assert (queries[1].error, queries[1].rows) == ("Binder Error", [])
    assert by_title["Malware"].queries == []
    # Row 2 was cited twice and is one fact.
    cited = [evidence_row.fact for evidence_row in by_title["Malware"].evidence]
    assert {fact.query_id for fact in cited} == {older.id}
    assert sorted(fact.query_row_index or 0 for fact in cited) == [0, 2]
    assert {fact.id for fact in read.facts} == {fact.id for fact in cited}
    # A fixed number of statements for all queries, facts and their cited rows,
    # however many there are.
    assert sum("case_triage_query" in statement for statement in statements) == 1
    assert sum("query_row_index" in statement for statement in statements) <= 4


async def test_query_and_cited_row_must_be_on_the_case(
    cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    other_case = await _case(cases)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    foreign = await triage.create_hypothesis(
        other_case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    with pytest.raises(TracecatValidationError, match="does not belong to this case"):
        await triage.record_query(
            case.id, title="Check", sql="select 1", hypothesis_id=foreign.id
        )
    with pytest.raises(TracecatNotFoundError):
        await triage.record_query(uuid.uuid4(), title="Check", sql="select 1")
    elsewhere = await triage.record_query(
        other_case.id, title="Check", sql="select 1", records=[{"n": 1}]
    )
    here = await triage.record_query(
        case.id, title="Check", sql="select 1", records=[{"n": 1}]
    )
    cite = FactCreate(
        statement="One row",
        citation=Citation(type=CitationType.QUERY_RESULT, ref="qr_1"),
    )
    path = FactCreate(
        statement="A field",
        citation=Citation(type=CitationType.PAYLOAD_PATH, ref="$.a"),
    )

    with pytest.raises(TracecatValidationError, match="not run on this case"):
        await triage.record_fact(
            case.id, cite, query_id=elsewhere.id, query_row_index=0
        )
    with pytest.raises(TracecatValidationError, match="not a stored row"):
        await triage.record_fact(case.id, cite, query_id=here.id, query_row_index=1)
    with pytest.raises(TracecatValidationError, match="Only a query_result"):
        await triage.record_fact(case.id, path, query_id=here.id, query_row_index=0)
    plain = await triage.record_fact(case.id, cite)
    assert (plain.fact.query_id, plain.fact.query_row_index) == (None, None)

    recorded = await triage.record_fact(case.id, path)
    with pytest.raises(TracecatValidationError, match="different cases"):
        await triage.weigh_fact(
            recorded.fact.id,
            EvidenceCreate(
                hypothesis_id=foreign.id,
                stance=EvidenceStance.SUPPORTS,
                level=EvidenceLevel.HIGH,
            ),
        )
    assert hypothesis.evidence == []


# === Facts, evidence and intents ===


def _fact(ref: str, statement: str = "A field") -> FactCreate:
    return FactCreate(
        statement=statement, citation=Citation(type=CitationType.PAYLOAD_PATH, ref=ref)
    )


async def test_one_fact_per_citation_and_one_evidence_row_per_hypothesis(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await _queued(session, case)
    theft = await triage.create_hypothesis(
        case.id,
        _hypothesis(mitre_tactic=MitreTactic.CREDENTIAL_ACCESS),
        source=HypothesisSource.AGENT,
    )
    impact = await triage.create_hypothesis(
        case.id,
        _hypothesis("Ransomware", mitre_tactic=MitreTactic.IMPACT),
        source=HypothesisSource.AGENT,
    )

    first = await triage.record_fact(case.id, _fact("$.cmdline", "The command line"))
    again = await triage.record_fact(case.id, _fact(" $.CmdLine ", "Reworded"))
    assert (first.created, again.created) == (True, False)
    assert again.fact.id == first.fact.id
    assert again.fact.statement == "The command line"

    for hypothesis, level in ((theft, EvidenceLevel.HIGH), (impact, EvidenceLevel.LOW)):
        await triage.weigh_fact(
            first.fact.id,
            EvidenceCreate(
                hypothesis_id=hypothesis.id,
                stance=EvidenceStance.SUPPORTS,
                level=level,
            ),
        )
    # Weighing the same pair again replaces the earlier evidence.
    revised = await triage.weigh_fact(
        first.fact.id,
        EvidenceCreate(
            hypothesis_id=impact.id,
            stance=EvidenceStance.NEUTRAL,
            level=EvidenceLevel.CRITICAL,
            reasoning="Unrelated to encryption",
        ),
    )
    assert revised.level is EvidenceLevel.INFORMATIONAL

    read = await triage.recompute(case.id)

    assert [fact.id for fact in read.facts] == [first.fact.id]
    assert read.facts[0].counted is True
    by_title = {hypothesis.title: hypothesis for hypothesis in read.hypotheses}
    [supported] = by_title["Credential theft"].evidence
    [neutral] = by_title["Ransomware"].evidence
    assert (supported.counted, supported.counted_direction) == (True, "malicious")
    assert (neutral.id, neutral.counted) == (revised.id, False)
    assert neutral.reasoning == "Unrelated to encryption"
    # One fact, counted once: prior odds 1/19 * 6.
    assert read.posterior_bps == 2_400


async def test_refutation_does_not_move_the_score_or_decide_the_case(
    session: AsyncSession,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=0)
            ]
        )
    )
    case = await _case(cases, severity=CaseSeverity.INFORMATIONAL)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    await _observe(
        triage,
        hypothesis.id,
        _observation(
            "$.a", stance=EvidenceStance.REFUTES, level=EvidenceLevel.CRITICAL
        ),
    )

    read = await triage.recompute(case.id)

    # The informational prior equals the benign threshold; without a counted
    # benign fact that is not a verdict, so nothing is closed.
    assert read.prior_bps == read.posterior_bps == 100
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert read.confidence_bps is None
    assert read.auto_closed is False
    assert read.hypotheses[0].evidence[0].counted is False
    await session.refresh(case)
    assert case.verdict == CaseVerdict.UNKNOWN
    assert case.status == CaseStatus.NEW


async def test_informational_case_without_evidence_stays_unknown_and_open(
    session: AsyncSession,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=0)
            ]
        )
    )
    case = await _case(cases, severity=CaseSeverity.INFORMATIONAL)

    read = await triage.recompute(case.id)

    assert read.posterior_bps == 100
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert read.confidence_bps is None
    assert read.auto_closed is False
    await session.refresh(case)
    assert case.status == CaseStatus.NEW


async def test_intent_is_stored_before_its_query_and_linked_to_facts(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    other_case = await _case(cases)
    await _queued(session, case)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    foreign = await triage.create_hypothesis(
        other_case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    with pytest.raises(TracecatValidationError, match="does not belong to this case"):
        await triage.record_intent(
            case.id, IntentCreate(question="Check", hypothesis_id=foreign.id)
        )

    intent = await triage.record_intent(
        case.id,
        IntentCreate(
            question="Did the host beacon?",
            hypothesis_id=hypothesis.id,
            supports_if="Regular connections to one external host",
            refutes_if="No outbound connections",
        ),
    )
    failing = await triage.record_intent(case.id, IntentCreate(question="Explore"))
    assert intent.status == "pending"

    with pytest.raises(TracecatValidationError, match="does not belong to this case"):
        await triage.record_query(
            other_case.id, title="Check", sql="select 1", intent_id=intent.id
        )
    query = await triage.record_query(
        case.id,
        title="Did the host beacon?",
        sql="select 1",
        hypothesis_id=hypothesis.id,
        intent_id=intent.id,
        records=[{"n": 1}],
    )
    await triage.record_query(
        case.id, title="Explore", sql="nope", intent_id=failing.id, error="Bad SQL"
    )
    recorded = await triage.record_fact(
        case.id,
        FactCreate(
            statement="One connection",
            citation=Citation(type=CitationType.QUERY_RESULT, ref="qr_1"),
        ),
        query_id=query.id,
        query_row_index=0,
    )

    read = await triage.get_triage(case.id)

    assert read is not None
    assert query.intent_id == intent.id
    assert recorded.fact.intent_id == intent.id
    assert [(i.id, i.status) for i in read.intents] == [
        (intent.id, "completed"),
        (failing.id, "failed"),
    ]
    assert read.intents[0].supports_if == "Regular connections to one external host"
    assert read.intents[0].refutes_if == "No outbound connections"
    assert [fact.intent_id for fact in read.facts] == [intent.id]


async def test_deleting_a_hypothesis_keeps_its_queries_at_the_triage_level(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await _queued(session, case)
    hypothesis = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    query = await triage.record_query(
        case.id, title="Check", sql="select 1", hypothesis_id=hypothesis.id
    )
    await session.execute(
        sa.delete(CaseHypothesis).where(CaseHypothesis.id == hypothesis.id)
    )
    await session.commit()

    read = await triage.get_triage(case.id)

    assert read is not None and read.hypotheses == []
    assert [stored.id for stored in read.queries] == [query.id]


async def _benign_case(
    cases: CasesService, triage: CaseTriageService, *, analyst: bool = False
) -> tuple[Case, HypothesisRead]:
    """A case in the benign band on counted benign evidence, with one open
    malicious hypothesis."""
    case = await _case(cases)
    malicious = await triage.create_hypothesis(
        case.id,
        _hypothesis(),
        source=HypothesisSource.ANALYST if analyst else HypothesisSource.AGENT,
    )
    await _observe(
        triage,
        malicious.id,
        _observation(
            "$.a", direction=HypothesisKind.BENIGN, level=EvidenceLevel.CRITICAL
        ),
    )
    return case, malicious


async def _check(
    triage: CaseTriageService,
    hypothesis: HypothesisRead,
    *,
    records: list[object] | None = None,
    error: str | None = None,
) -> IntentRead:
    intent = await triage.record_intent(
        hypothesis.case_id,
        IntentCreate(
            question="Look for it",
            hypothesis_id=hypothesis.id,
            supports_if="A row",
            refutes_if="No row",
        ),
    )
    await triage.record_query(
        hypothesis.case_id,
        title="Look for it",
        sql="select 1",
        hypothesis_id=hypothesis.id,
        intent_id=intent.id,
        records=records if records is not None else [],
        error=error,
    )
    return intent


def _gaps(read: CaseTriageRead) -> list[tuple[uuid.UUID, CoverageGap]]:
    return [(item.hypothesis_id, item.reason) for item in read.untested_malicious]


@pytest.mark.parametrize("analyst", [False, True])
async def test_benign_needs_every_malicious_hypothesis_tested(
    session: AsyncSession,
    cases: CasesService,
    settings: CaseTriageSettingsService,
    triage: CaseTriageService,
    analyst: bool,
) -> None:
    await settings.update_settings(
        CaseTriageSettingsUpdate(
            auto_close_rules=[
                AutoCloseRule(verdict=CaseVerdict.BENIGN, min_confidence_bps=9000)
            ]
        )
    )
    case, malicious = await _benign_case(cases, triage, analyst=analyst)

    # Open: the posterior is in the benign band, the verdict is not benign.
    read = await triage.recompute(case.id)
    assert read.posterior_bps is not None
    assert read.posterior_bps <= BENIGN_THRESHOLD_BPS
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert read.confidence_bps is None
    assert read.auto_closed is False
    assert _gaps(read) == [(malicious.id, CoverageGap.OPEN)]
    posterior = read.posterior_bps

    # A status alone is not a check.
    await triage.update_hypothesis_status(malicious.id, HypothesisStatus.REFUTED)
    read = await triage.recompute(case.id)
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert _gaps(read) == [(malicious.id, CoverageGap.NOT_CHECKED)]

    # Neither is a query that failed, nor one that tested no hypothesis.
    await _check(triage, malicious, error="Bad SQL")
    exploratory = await triage.record_intent(case.id, IntentCreate(question="Explore"))
    await triage.record_query(
        case.id, title="Explore", sql="select 1", intent_id=exploratory.id
    )
    read = await triage.recompute(case.id)
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert _gaps(read) == [(malicious.id, CoverageGap.NOT_CHECKED)]

    # A completed query that found nothing is a check; the score is unmoved.
    await _check(triage, malicious)
    assert (await triage.preview_score(case.id)).verdict is CaseVerdict.BENIGN
    read = await triage.recompute(case.id)
    assert read.posterior_bps == posterior
    assert read.engine_verdict == CaseVerdict.BENIGN
    assert read.confidence_bps == 10_000 - posterior
    assert read.untested_malicious == []
    assert read.auto_closed is True
    await session.refresh(case)
    assert case.verdict == CaseVerdict.BENIGN


@pytest.mark.parametrize(
    "status", [HypothesisStatus.REFUTED, HypothesisStatus.INCONCLUSIVE]
)
async def test_child_hypotheses_are_covered_on_their_own(
    cases: CasesService, triage: CaseTriageService, status: HypothesisStatus
) -> None:
    case, parent = await _benign_case(cases, triage)
    await _rule_out(triage, parent.id)
    child = await triage.create_hypothesis(
        case.id,
        _hypothesis("Token replay", parent_id=parent.id),
        source=HypothesisSource.AGENT,
    )

    # A tested, refuted parent does not cover its open child.
    read = await triage.recompute(case.id)
    assert read.engine_verdict == CaseVerdict.UNKNOWN
    assert _gaps(read) == [(child.id, CoverageGap.OPEN)]

    # A refuted or inconclusive child still needs a check of its own.
    await triage.update_hypothesis_status(child.id, status)
    read = await triage.recompute(case.id)
    assert _gaps(read) == [(child.id, CoverageGap.NOT_CHECKED)]

    # Evidence weighed against it is a check too.
    await _observe(triage, child.id, _observation("$.b", stance=EvidenceStance.REFUTES))
    read = await triage.recompute(case.id)
    assert read.engine_verdict == CaseVerdict.BENIGN
    assert read.untested_malicious == []


async def test_untested_hypotheses_do_not_hold_back_a_true_positive(
    cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    proven = await triage.create_hypothesis(
        case.id, _hypothesis(), source=HypothesisSource.AGENT
    )
    untouched = await triage.create_hypothesis(
        case.id, _hypothesis("Insider"), source=HypothesisSource.ANALYST
    )
    await _prove_malicious(triage, proven.id)

    read = await triage.recompute(case.id)

    assert read.engine_verdict == CaseVerdict.TRUE_POSITIVE
    assert read.confidence_bps == read.posterior_bps
    assert untouched.id in {item.hypothesis_id for item in read.untested_malicious}


async def test_empty_result_is_an_outcome_on_the_intent_not_a_fact(
    session: AsyncSession, cases: CasesService, triage: CaseTriageService
) -> None:
    case = await _case(cases)
    await _queued(session, case)
    benign = await triage.create_hypothesis(
        case.id,
        _hypothesis("Scheduled job", kind=HypothesisKind.BENIGN),
        source=HypothesisSource.AGENT,
    )
    before = await triage.preview_score(case.id)

    pending = await triage.record_intent(case.id, IntentCreate(question="Pending"))
    empty = await _check(triage, benign)
    found = await _check(triage, benign, records=[{"n": 1}, {"n": 2}])
    failed = await _check(triage, benign, error="Bad SQL")
    read = await triage.get_triage(case.id)

    assert read is not None
    assert {i.id: (i.status, i.row_count, i.outcome) for i in read.intents} == {
        pending.id: (IntentStatus.PENDING, None, None),
        empty.id: (IntentStatus.COMPLETED, 0, IntentOutcome.NOT_FOUND),
        found.id: (IntentStatus.COMPLETED, 2, IntentOutcome.FOUND),
        failed.id: (IntentStatus.FAILED, None, None),
    }
    # No fact comes from the empty result and the score has not moved.
    assert read.facts == []
    assert await triage.preview_score(case.id) == before

    # It has no record, so it cannot be cited in support of the benign hypothesis.
    empty_query = next(
        query
        for hypothesis in read.hypotheses
        for query in hypothesis.queries
        if query.intent_id == empty.id
    )
    with pytest.raises(TracecatValidationError):
        await triage.record_fact(
            case.id,
            FactCreate(
                statement="Nothing found",
                citation=Citation(type=CitationType.QUERY_RESULT, ref="qr_empty"),
            ),
            query_id=empty_query.id,
            query_row_index=0,
        )
    assert (await triage.preview_score(case.id)).verdict is CaseVerdict.UNKNOWN
