import random
import uuid

import pytest

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage import engine
from tracecat.triage.engine import ScoringObservation, score
from tracecat.triage.enums import EvidenceLevel, MitreTactic, ObservationDirection

MAL = ObservationDirection.SUPPORTS_MALICIOUS
BEN = ObservationDirection.SUPPORTS_BENIGN


def obs(
    tactic: MitreTactic = MitreTactic.EXECUTION,
    direction: ObservationDirection = MAL,
    level: EvidenceLevel = EvidenceLevel.HIGH,
    citation_key: str | None = None,
    **kwargs: bool,
) -> ScoringObservation:
    return ScoringObservation(
        id=uuid.uuid4(),
        mitre_tactic=tactic,
        direction=direction,
        level=level,
        citation_key=citation_key or uuid.uuid4().hex,
        **kwargs,
    )


def test_no_observations_returns_prior() -> None:
    result = score(1_000, [])
    assert result.posterior_bps == 1_000
    assert result.verdict is CaseVerdict.UNKNOWN
    assert result.confidence_bps is None
    assert result.counted_ids == frozenset()


def test_single_observation_matches_bayes_rule() -> None:
    # prior odds 1/9, LR 6 -> odds 6/9 -> p = 0.4
    assert score(1_000, [obs(level=EvidenceLevel.HIGH)]).posterior_bps == 4_000


def test_benign_observation_uses_reciprocal() -> None:
    # prior odds 1, LR 1/6 -> p = 1/7
    assert score(5_000, [obs(direction=BEN)]).posterior_bps == 1_429


def test_same_tactic_counts_only_strongest() -> None:
    weak = obs(level=EvidenceLevel.LOW)
    strong = obs(level=EvidenceLevel.CRITICAL)
    result = score(1_000, [weak, strong])
    assert result.counted_ids == {strong.id}
    assert result.posterior_bps == score(1_000, [strong]).posterior_bps


def test_different_tactics_accumulate() -> None:
    a = obs(MitreTactic.EXECUTION)
    b = obs(MitreTactic.PERSISTENCE)
    result = score(1_000, [a, b])
    assert result.counted_ids == {a.id, b.id}
    # odds (1/9) * 36 = 4 -> p = 0.8
    assert result.posterior_bps == 8_000
    assert result.verdict is CaseVerdict.SUSPICIOUS


def test_duplicate_citation_counts_once_across_tactics() -> None:
    a = obs(MitreTactic.EXECUTION, citation_key="row:1")
    b = obs(MitreTactic.PERSISTENCE, citation_key="row:1")
    result = score(1_000, [a, b])
    assert len(result.counted_ids) == 1
    assert result.posterior_bps == 4_000


def test_uncited_observation_is_ignored() -> None:
    result = score(1_000, [obs(cited=False, level=EvidenceLevel.DECISIVE)])
    assert result.posterior_bps == 1_000
    assert result.counted_ids == frozenset()


def test_opposing_observations_in_one_tactic_cancel() -> None:
    assert score(1_000, [obs(), obs(direction=BEN)]).posterior_bps == 1_000


@pytest.mark.parametrize(
    ("prior_bps", "posterior_bps"),
    # odds (1/9) * 100 -> p = 100/109; odds (1/19) * 100 -> p = 100/119
    [(1_000, 9_174), (500, 8_403)],
)
def test_one_decisive_observation(prior_bps: int, posterior_bps: int) -> None:
    result = score(prior_bps, [obs(level=EvidenceLevel.DECISIVE)])
    assert result.posterior_bps == posterior_bps
    decided = result.verdict is CaseVerdict.TRUE_POSITIVE
    assert result.confidence_bps == (posterior_bps if decided else None)


def test_decisive_benign_observation_uses_the_reciprocal() -> None:
    result = score(2_000, [obs(direction=BEN, level=EvidenceLevel.DECISIVE)])
    # odds (1/4) / 100 -> p = 1/401
    assert result.posterior_bps == 25
    assert result.verdict is CaseVerdict.BENIGN
    assert result.confidence_bps == 9_975


def test_contrary_evidence_still_moves_a_decisive_observation() -> None:
    decisive = obs(level=EvidenceLevel.DECISIVE)
    alibi = obs(MitreTactic.PERSISTENCE, direction=BEN, level=EvidenceLevel.CRITICAL)
    result = score(1_000, [decisive, alibi])
    assert result.counted_ids == {decisive.id, alibi.id}
    # odds (1/9) * 100 / 12 -> p = 100/208
    assert result.posterior_bps == 4_808
    assert result.verdict is CaseVerdict.UNKNOWN


def test_posterior_is_clamped_not_gated() -> None:
    tactics = list(MitreTactic)[:6]
    for_it = [obs(tactic, level=EvidenceLevel.DECISIVE) for tactic in tactics]
    against = [
        obs(tactic, direction=BEN, level=EvidenceLevel.DECISIVE) for tactic in tactics
    ]
    assert score(1_000, for_it).posterior_bps == 9_999
    assert score(1_000, against).posterior_bps == 1


def test_posterior_is_clamped() -> None:
    many = [obs(t, level=EvidenceLevel.CRITICAL) for t in MitreTactic]
    assert score(9_999, many).posterior_bps == 9_999
    benign = [obs(t, BEN, EvidenceLevel.CRITICAL) for t in MitreTactic]
    assert score(1, benign).posterior_bps == 1
    assert score(0, []).posterior_bps == 1
    assert score(10_000, []).posterior_bps == 9_999


def test_result_is_order_independent() -> None:
    rng = random.Random(7)
    items = [
        obs(
            rng.choice(list(MitreTactic)),
            rng.choice([MAL, BEN]),
            rng.choice(list(EvidenceLevel)),
            citation_key=f"k{rng.randrange(12)}",
        )
        for _ in range(40)
    ]
    expected = score(1_000, items)
    for _ in range(20):
        rng.shuffle(items)
        assert score(1_000, items) == expected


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
    assert engine.verdict_for(bps) is verdict
    assert engine.confidence_for(bps) == confidence


def test_resolve_prior_uses_override_then_default() -> None:
    assert engine.resolve_prior_bps(CaseSeverity.HIGH) == 1_000
    assert engine.resolve_prior_bps(CaseSeverity.HIGH, {"high": 3_000}) == 3_000
    assert engine.resolve_prior_bps(CaseSeverity.LOW, {"high": 3_000}) == 200
    assert engine.resolve_prior_bps(CaseSeverity.LOW, {"low": 0}) == 1


@pytest.mark.parametrize("bps", [1, 100, 2_500, 5_000, 9_756, 9_999])
def test_log_odds_round_trip(bps: int) -> None:
    assert engine.log_odds_to_bps(engine.bps_to_log_odds(bps)) == bps
