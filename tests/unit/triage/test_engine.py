import math
import random
import uuid

import pytest

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage import engine
from tracecat.triage.constants import (
    DEFAULT_SEVERITY_PRIORS_BPS,
    LEVEL_LIKELIHOOD_RATIOS,
)
from tracecat.triage.engine import ScoringEvidence, TacticSlot, score
from tracecat.triage.enums import (
    EvidenceDirection,
    EvidenceLevel,
    EvidenceStance,
    HypothesisKind,
    MitreTactic,
)

MAL = HypothesisKind.MALICIOUS
BEN = HypothesisKind.BENIGN
SUPPORTS = EvidenceStance.SUPPORTS
REFUTES = EvidenceStance.REFUTES
NEUTRAL = EvidenceStance.NEUTRAL
BENIGN_ROOT = uuid.UUID(int=1)
"""Slot of a benign root hypothesis, which has no MITRE tactic."""


def weigh(
    slot: TacticSlot = MitreTactic.EXECUTION,
    kind: HypothesisKind = MAL,
    level: EvidenceLevel = EvidenceLevel.HIGH,
    fact: str | None = None,
    stance: EvidenceStance = SUPPORTS,
    cited: bool = True,
) -> ScoringEvidence:
    return ScoringEvidence(
        id=uuid.uuid4(),
        fact_key=fact or uuid.uuid4().hex,
        hypothesis_kind=kind,
        stance=stance,
        level=level,
        slot=slot,
        cited=cited,
    )


def benign(
    level: EvidenceLevel = EvidenceLevel.HIGH,
    fact: str | None = None,
    slot: TacticSlot = BENIGN_ROOT,
) -> ScoringEvidence:
    return weigh(slot, BEN, level, fact)


def odds_ratio(prior_bps: int, posterior_bps: int) -> float:
    def odds(bps: int) -> float:
        return bps / (10_000 - bps)

    return odds(posterior_bps) / odds(prior_bps)


def test_no_evidence_returns_prior() -> None:
    result = score(1_000, [])
    assert result.posterior_bps == 1_000
    assert result.verdict is CaseVerdict.UNKNOWN
    assert result.confidence_bps is None
    assert result.counted_ids == frozenset()


def test_support_for_a_malicious_hypothesis_raises_by_bayes_rule() -> None:
    # prior odds 1/9, LR 6 -> odds 6/9 -> p = 0.4
    result = score(1_000, [weigh(level=EvidenceLevel.HIGH)])
    assert result.posterior_bps == 4_000
    assert set(result.counted_directions.values()) == {EvidenceDirection.MALICIOUS}


def test_support_for_a_benign_hypothesis_lowers_by_the_reciprocal() -> None:
    # prior odds 1, LR 1/6 -> p = 1/7
    result = score(5_000, [benign()])
    assert result.posterior_bps == 1_429
    assert set(result.counted_directions.values()) == {EvidenceDirection.BENIGN}


@pytest.mark.parametrize("kind", [MAL, BEN])
@pytest.mark.parametrize("stance", [REFUTES, NEUTRAL])
def test_refuting_and_neutral_evidence_does_not_move_the_score(
    kind: HypothesisKind, stance: EvidenceStance
) -> None:
    result = score(
        1_000, [weigh(kind=kind, stance=stance, level=EvidenceLevel.DECISIVE)]
    )
    assert result.posterior_bps == 1_000
    assert result.counted_ids == frozenset()
    assert result.verdict is CaseVerdict.UNKNOWN


def test_refuting_a_malicious_hypothesis_leaves_other_evidence_alone() -> None:
    support = weigh(MitreTactic.EXECUTION)
    refutation = weigh(
        MitreTactic.PERSISTENCE, stance=REFUTES, level=EvidenceLevel.CRITICAL
    )
    result = score(1_000, [support, refutation])
    assert result.counted_ids == {support.id}
    assert result.posterior_bps == 4_000


def test_same_tactic_counts_only_strongest_fact() -> None:
    weak = weigh(level=EvidenceLevel.LOW)
    strong = weigh(level=EvidenceLevel.CRITICAL)
    result = score(1_000, [weak, strong])
    assert result.counted_ids == {strong.id}
    assert result.posterior_bps == score(1_000, [strong]).posterior_bps


def test_different_tactics_accumulate() -> None:
    a = weigh(MitreTactic.EXECUTION)
    b = weigh(MitreTactic.PERSISTENCE)
    result = score(1_000, [a, b])
    assert result.counted_ids == {a.id, b.id}
    # odds (1/9) * 36 = 4 -> p = 0.8
    assert result.posterior_bps == 8_000
    assert result.verdict is CaseVerdict.SUSPICIOUS


def test_one_fact_under_several_hypotheses_counts_once() -> None:
    readings = [
        weigh(MitreTactic.EXECUTION, fact="row:1"),
        weigh(MitreTactic.PERSISTENCE, fact="row:1"),
        weigh(MitreTactic.IMPACT, fact="row:1"),
    ]
    result = score(1_000, readings)
    assert len(result.counted_ids) == 1
    assert result.posterior_bps == 4_000


def test_tactic_less_hypotheses_share_the_slot_of_their_root() -> None:
    root_a, root_b = uuid.uuid4(), uuid.uuid4()
    same_root = score(5_000, [benign(slot=root_a), benign(slot=root_a)])
    two_roots = score(5_000, [benign(slot=root_a), benign(slot=root_b)])
    assert len(same_root.counted_ids) == 1
    assert len(two_roots.counted_ids) == 2
    assert two_roots.posterior_bps < same_root.posterior_bps


def test_uncited_fact_is_ignored() -> None:
    result = score(1_000, [weigh(cited=False, level=EvidenceLevel.DECISIVE)])
    assert result.posterior_bps == 1_000
    assert result.counted_ids == frozenset()


def test_fact_supporting_both_sides_equally_cancels() -> None:
    result = score(1_000, [weigh(fact="row:1"), benign(fact="row:1")])
    assert result.posterior_bps == 1_000
    assert result.counted_ids == frozenset()


def test_fact_supporting_both_sides_nets_its_strongest_support() -> None:
    malicious = weigh(level=EvidenceLevel.CRITICAL, fact="row:1")
    result = score(
        1_000,
        [
            malicious,
            weigh(MitreTactic.IMPACT, level=EvidenceLevel.LOW, fact="row:1"),
            benign(EvidenceLevel.HIGH, fact="row:1"),
            benign(EvidenceLevel.LOW, fact="row:1", slot=uuid.uuid4()),
        ],
    )
    assert result.counted_ids == {malicious.id}
    # LR 12 for, 6 against -> the fact counts as 2.
    assert odds_ratio(1_000, result.posterior_bps) == pytest.approx(2.0, rel=1e-3)


def test_opposing_facts_cancel() -> None:
    assert score(1_000, [weigh(), benign()]).posterior_bps == 1_000


def test_one_assignment_beats_the_greedy_pick() -> None:
    """A greedy pass gives A the impact slot and loses B entirely."""
    a_impact = weigh(MitreTactic.IMPACT, level=EvidenceLevel.CRITICAL, fact="A")
    a_discovery = weigh(MitreTactic.DISCOVERY, level=EvidenceLevel.HIGH, fact="A")
    b_impact = weigh(MitreTactic.IMPACT, level=EvidenceLevel.CRITICAL, fact="B")
    result = score(500, [a_impact, a_discovery, b_impact])
    assert result.counted_ids == {a_discovery.id, b_impact.id}
    assert odds_ratio(500, result.posterior_bps) == pytest.approx(72.0, rel=1e-2)


def test_second_reading_of_a_fact_does_not_lower_the_posterior() -> None:
    """Regression: 432x fell to 72x once A was also read as critical/impact."""
    three = [
        weigh(MitreTactic.DISCOVERY, level=EvidenceLevel.HIGH, fact="A"),
        weigh(MitreTactic.IMPACT, level=EvidenceLevel.CRITICAL, fact="B"),
        weigh(MitreTactic.EXECUTION, level=EvidenceLevel.HIGH, fact="C"),
    ]
    before = score(500, three)
    assert before.posterior_bps == 9_579
    assert odds_ratio(500, before.posterior_bps) == pytest.approx(432.0, rel=1e-2)

    reread = weigh(MitreTactic.IMPACT, level=EvidenceLevel.CRITICAL, fact="A")
    after = score(500, [*three, reread])
    assert after.posterior_bps == 9_579
    assert after.verdict is before.verdict is CaseVerdict.TRUE_POSITIVE


def _random_case(rng: random.Random) -> list[ScoringEvidence]:
    slots: list[TacticSlot] = [
        *list(MitreTactic)[:4],
        *(uuid.UUID(int=n) for n in (1, 2)),
    ]
    return [
        weigh(
            rng.choice(slots),
            rng.choice([MAL, BEN]),
            rng.choice(list(EvidenceLevel)),
            fact=f"fact-{rng.randrange(6)}",
            stance=rng.choice([SUPPORTS, SUPPORTS, REFUTES, NEUTRAL]),
            cited=rng.random() > 0.1,
        )
        for _ in range(rng.randrange(0, 12))
    ]


def _raw_log_odds(prior_bps: int, evidence: list[ScoringEvidence]) -> float:
    """The unclamped log odds, so monotonicity is checked before rounding."""
    edges = engine._edges(evidence)
    raised = sum(e.weight for e in engine._assign(edges[EvidenceDirection.MALICIOUS]))
    lowered = sum(e.weight for e in engine._assign(edges[EvidenceDirection.BENIGN]))
    return engine.bps_to_log_odds(prior_bps) + raised - lowered


@pytest.mark.parametrize("seed", range(8))
def test_adding_support_is_monotone(seed: int) -> None:
    """Malicious support never lowers the posterior; benign never raises it."""
    rng = random.Random(seed)
    for _ in range(250):
        case = _random_case(rng)
        prior_bps = rng.choice(list(DEFAULT_SEVERITY_PRIORS_BPS.values()))
        before = score(prior_bps, case)
        for kind, sign in ((MAL, 1), (BEN, -1)):
            added = weigh(
                rng.choice(
                    [MitreTactic.EXECUTION, MitreTactic.IMPACT, uuid.UUID(int=1)]
                ),
                kind,
                rng.choice(list(EvidenceLevel)),
                fact=f"fact-{rng.randrange(8)}",
            )
            after = score(prior_bps, [*case, added])
            assert sign * (after.posterior_bps - before.posterior_bps) >= 0
            delta = _raw_log_odds(prior_bps, [*case, added]) - _raw_log_odds(
                prior_bps, case
            )
            assert sign * delta >= -1e-9


@pytest.mark.parametrize("seed", range(4))
def test_assignment_is_the_maximum(seed: int) -> None:
    rng = random.Random(seed)

    def brute(edges: list[engine._Edge]) -> float:
        facts = sorted({edge.fact_key for edge in edges})

        def best(index: int, used: frozenset[TacticSlot]) -> float:
            if index == len(facts):
                return 0.0
            total = best(index + 1, used)
            for edge in edges:
                if edge.fact_key == facts[index] and edge.slot not in used:
                    total = max(
                        total, edge.weight + best(index + 1, used | {edge.slot})
                    )
            return total

        return best(0, frozenset())

    for _ in range(200):
        for edges in engine._edges(_random_case(rng)).values():
            assigned = engine._assign(edges)
            assert len({e.fact_key for e in assigned}) == len(assigned)
            assert len({e.slot for e in assigned}) == len(assigned)
            assert math.isclose(sum(e.weight for e in assigned), brute(edges))


def test_result_does_not_depend_on_order_or_ids() -> None:
    rng = random.Random(7)
    for _ in range(50):
        items = _random_case(rng)
        expected = score(1_000, items)
        for _ in range(5):
            rng.shuffle(items)
            assert score(1_000, items) == expected
        renamed = [
            ScoringEvidence(
                id=uuid.uuid4(),
                fact_key=item.fact_key,
                hypothesis_kind=item.hypothesis_kind,
                stance=item.stance,
                level=item.level,
                slot=item.slot,
                cited=item.cited,
            )
            for item in items
        ]
        again = score(1_000, renamed)
        assert again.posterior_bps == expected.posterior_bps
        assert again.verdict is expected.verdict
        assert again.confidence_bps == expected.confidence_bps


@pytest.mark.parametrize(
    ("prior_bps", "posterior_bps"),
    # odds (1/9) * 100 -> p = 100/109; odds (1/19) * 100 -> p = 100/119
    [(1_000, 9_174), (500, 8_403)],
)
def test_one_decisive_fact(prior_bps: int, posterior_bps: int) -> None:
    result = score(prior_bps, [weigh(level=EvidenceLevel.DECISIVE)])
    assert result.posterior_bps == posterior_bps
    decided = result.verdict is CaseVerdict.TRUE_POSITIVE
    assert result.confidence_bps == (posterior_bps if decided else None)


def test_decisive_benign_fact_uses_the_reciprocal() -> None:
    result = score(2_000, [benign(EvidenceLevel.DECISIVE)])
    # odds (1/4) / 100 -> p = 1/401
    assert result.posterior_bps == 25
    assert result.verdict is CaseVerdict.BENIGN
    assert result.confidence_bps == 9_975


def test_contrary_evidence_still_moves_a_decisive_fact() -> None:
    decisive = weigh(level=EvidenceLevel.DECISIVE)
    alibi = benign(EvidenceLevel.CRITICAL)
    result = score(1_000, [decisive, alibi])
    assert result.counted_ids == {decisive.id, alibi.id}
    # odds (1/9) * 100 / 12 -> p = 100/208
    assert result.posterior_bps == 4_808
    assert result.verdict is CaseVerdict.UNKNOWN


def test_posterior_is_clamped() -> None:
    many = [weigh(t, level=EvidenceLevel.CRITICAL) for t in MitreTactic]
    assert score(9_999, many).posterior_bps == 9_999
    against = [benign(EvidenceLevel.CRITICAL, slot=uuid.uuid4()) for _ in range(15)]
    assert score(1, against).posterior_bps == 1
    assert score(0, []).posterior_bps == 1
    assert score(10_000, []).posterior_bps == 9_999


def test_zero_evidence_informational_case_stays_unknown() -> None:
    """The informational prior is the benign threshold; that is not a verdict."""
    prior_bps = DEFAULT_SEVERITY_PRIORS_BPS[CaseSeverity.INFORMATIONAL]
    result = score(prior_bps, [])
    assert result.posterior_bps == prior_bps == 100
    assert result.verdict is CaseVerdict.UNKNOWN
    assert result.confidence_bps is None


def test_refutation_alone_does_not_make_an_informational_case_benign() -> None:
    refuted = weigh(stance=REFUTES, level=EvidenceLevel.CRITICAL)
    result = score(100, [refuted])
    assert result.verdict is CaseVerdict.UNKNOWN
    assert result.confidence_bps is None


def test_benign_needs_a_counted_benign_fact() -> None:
    weakest = benign(EvidenceLevel.INFORMATIONAL)
    result = score(100, [weakest])
    assert result.verdict is CaseVerdict.BENIGN
    assert result.confidence_bps == 10_000 - result.posterior_bps
    # Cancelled out by the same fact supporting a malicious hypothesis.
    cancelled = score(100, [weakest, weigh(fact=weakest.fact_key)])
    assert cancelled.verdict is CaseVerdict.UNKNOWN


def test_true_positive_needs_a_counted_malicious_fact() -> None:
    # A prior override inside the malicious band is not evidence.
    assert score(9_500, []).verdict is CaseVerdict.UNKNOWN
    assert score(9_950, [benign(EvidenceLevel.LOW)]).verdict is CaseVerdict.UNKNOWN
    decided = score(9_500, [weigh(level=EvidenceLevel.LOW)])
    assert decided.verdict is CaseVerdict.TRUE_POSITIVE
    assert decided.confidence_bps == decided.posterior_bps


@pytest.mark.parametrize(
    ("bps", "verdict", "confidence"),
    [
        (9_000, CaseVerdict.TRUE_POSITIVE, 9_000),
        (9_999, CaseVerdict.TRUE_POSITIVE, 9_999),
        # Undecided verdicts have no confidence.
        (8_999, CaseVerdict.SUSPICIOUS, None),
        (5_000, CaseVerdict.SUSPICIOUS, None),
        (4_999, CaseVerdict.UNKNOWN, None),
        (101, CaseVerdict.UNKNOWN, None),
        (100, CaseVerdict.BENIGN, 9_900),
        (1, CaseVerdict.BENIGN, 9_999),
    ],
)
def test_verdict_bands(bps: int, verdict: CaseVerdict, confidence: int | None) -> None:
    decided = engine.verdict_for(bps, malicious_evidence=True, benign_evidence=True)
    assert decided is verdict
    assert engine.confidence_for(bps, decided) == confidence


def test_benign_verdict_needs_coverage() -> None:
    evidence = [benign(EvidenceLevel.CRITICAL)]
    covered = score(500, evidence)
    blocked = score(500, evidence, benign_covered=False)

    assert covered.verdict is CaseVerdict.BENIGN
    assert covered.confidence_bps == 10_000 - covered.posterior_bps
    # Coverage gates the verdict only: the posterior and what counts are the same.
    assert blocked.verdict is CaseVerdict.UNKNOWN
    assert blocked.confidence_bps is None
    assert blocked.posterior_bps == covered.posterior_bps
    assert blocked.counted_directions == covered.counted_directions


@pytest.mark.parametrize("bps", [9_000, 8_999, 5_000, 4_999])
def test_coverage_does_not_change_other_verdicts(bps: int) -> None:
    flags = {"malicious_evidence": True, "benign_evidence": True}
    assert engine.verdict_for(bps, benign_covered=False, **flags) is engine.verdict_for(
        bps, **flags
    )


def test_true_positive_does_not_need_coverage() -> None:
    evidence = [
        weigh(tactic, level=EvidenceLevel.CRITICAL)
        for tactic in (
            MitreTactic.EXECUTION,
            MitreTactic.PERSISTENCE,
            MitreTactic.EXFILTRATION,
        )
    ]
    assert score(500, evidence, benign_covered=False) == score(500, evidence)
    assert score(500, evidence).verdict is CaseVerdict.TRUE_POSITIVE


def test_frozen_constants() -> None:
    assert engine.ENGINE_VERSION == "bayes-v1"
    assert LEVEL_LIKELIHOOD_RATIOS == {
        EvidenceLevel.INFORMATIONAL: 1.2,
        EvidenceLevel.LOW: 1.5,
        EvidenceLevel.MEDIUM: 2.5,
        EvidenceLevel.HIGH: 6.0,
        EvidenceLevel.CRITICAL: 12.0,
        EvidenceLevel.DECISIVE: 100.0,
    }


def test_resolve_prior_uses_override_then_default() -> None:
    assert engine.resolve_prior_bps(CaseSeverity.HIGH) == 1_000
    assert engine.resolve_prior_bps(CaseSeverity.HIGH, {"high": 3_000}) == 3_000
    assert engine.resolve_prior_bps(CaseSeverity.LOW, {"high": 3_000}) == 200
    assert engine.resolve_prior_bps(CaseSeverity.LOW, {"low": 0}) == 1


@pytest.mark.parametrize("bps", [1, 100, 2_500, 5_000, 9_756, 9_999])
def test_log_odds_round_trip(bps: int) -> None:
    assert engine.log_odds_to_bps(engine.bps_to_log_odds(bps)) == bps
