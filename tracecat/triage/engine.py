"""Deterministic Bayesian scoring for case triage.

Pure functions, no I/O. The agent supplies observations; this module alone
turns them into a posterior, a verdict and a confidence. Replacing the model
means replacing this file and recomputing from the stored observations.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage.constants import (
    BENIGN_THRESHOLD_BPS,
    BPS_SCALE,
    DEFAULT_SEVERITY_PRIORS_BPS,
    ENGINE_VERSION,
    EXCULPATORY_POSTERIOR_BPS,
    LEVEL_LIKELIHOOD_RATIOS,
    MALICIOUS_THRESHOLD_BPS,
    MAX_BPS,
    MIN_BPS,
    SMOKING_GUN_POSTERIOR_BPS,
    SUSPICIOUS_THRESHOLD_BPS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
    VERDICT_SUSPICIOUS,
    VERDICT_UNDECIDED,
)
from tracecat.triage.enums import EvidenceLevel, MitreTactic, ObservationDirection


@dataclass(frozen=True, slots=True)
class ScoringObservation:
    id: uuid.UUID
    mitre_tactic: MitreTactic
    direction: ObservationDirection
    level: EvidenceLevel
    citation_key: str
    cited: bool = True
    is_smoking_gun: bool = False
    is_exculpatory: bool = False


@dataclass(frozen=True, slots=True)
class ScoreResult:
    prior_bps: int
    posterior_bps: int
    confidence_bps: int
    """Probability the verdict is right: the posterior for malicious-leaning
    verdicts, its complement for benign-leaning ones."""
    verdict: CaseVerdict
    counted_ids: frozenset[uuid.UUID]
    """Observations that moved the score."""
    smoking_gun: bool = False
    exculpatory: bool = False
    engine_version: str = field(default=ENGINE_VERSION)


def clamp_bps(bps: int) -> int:
    return max(MIN_BPS, min(MAX_BPS, bps))


def bps_to_log_odds(bps: int) -> float:
    p = clamp_bps(bps) / BPS_SCALE
    return math.log(p / (1.0 - p))


def log_odds_to_bps(log_odds: float) -> int:
    # Guard exp overflow; anything this extreme clamps anyway.
    if log_odds > 50:
        return MAX_BPS
    if log_odds < -50:
        return MIN_BPS
    p = 1.0 / (1.0 + math.exp(-log_odds))
    return clamp_bps(round(p * BPS_SCALE))


def resolve_prior_bps(
    severity: CaseSeverity, overrides: Mapping[str, int] | None = None
) -> int:
    """Prior for a case severity: workspace override, else the default."""
    if overrides and (value := overrides.get(severity.value)) is not None:
        return clamp_bps(int(value))
    return DEFAULT_SEVERITY_PRIORS_BPS[severity]


def verdict_for(posterior_bps: int) -> CaseVerdict:
    if posterior_bps >= MALICIOUS_THRESHOLD_BPS:
        return VERDICT_MALICIOUS
    if posterior_bps <= BENIGN_THRESHOLD_BPS:
        return VERDICT_BENIGN
    if posterior_bps >= SUSPICIOUS_THRESHOLD_BPS:
        return VERDICT_SUSPICIOUS
    return VERDICT_UNDECIDED


def confidence_for(posterior_bps: int) -> int:
    if posterior_bps >= SUSPICIOUS_THRESHOLD_BPS:
        return posterior_bps
    return BPS_SCALE - posterior_bps


def _strength(obs: ScoringObservation) -> float:
    return LEVEL_LIKELIHOOD_RATIOS[obs.level]


def score(prior_bps: int, observations: Iterable[ScoringObservation]) -> ScoreResult:
    """Combine a prior with observations into a posterior and verdict.

    1. Uncited observations are ignored.
    2. The same citation counts once per direction (strongest wins).
    3. Within a MITRE tactic only the strongest observation per direction
       counts, since evidence inside a tactic is correlated.
    4. A smoking gun floors the posterior and exculpatory evidence caps it.
       When both are present neither gate applies.

    Ties break on observation ID so the result does not depend on input order.
    """
    prior_bps = clamp_bps(prior_bps)
    cited = [o for o in observations if o.cited]

    def rank(o: ScoringObservation) -> tuple[float, str]:
        return (_strength(o), str(o.id))

    by_citation: dict[tuple[str, ObservationDirection], ScoringObservation] = {}
    for obs in cited:
        key = (obs.citation_key, obs.direction)
        if (cur := by_citation.get(key)) is None or rank(obs) > rank(cur):
            by_citation[key] = obs

    by_tactic: dict[tuple[MitreTactic, ObservationDirection], ScoringObservation] = {}
    for obs in by_citation.values():
        key = (obs.mitre_tactic, obs.direction)
        if (cur := by_tactic.get(key)) is None or rank(obs) > rank(cur):
            by_tactic[key] = obs

    log_odds = bps_to_log_odds(prior_bps)
    # Sum in a fixed order so float rounding is reproducible.
    for obs in sorted(by_tactic.values(), key=lambda o: str(o.id)):
        delta = math.log(_strength(obs))
        if obs.direction is ObservationDirection.SUPPORTS_MALICIOUS:
            log_odds += delta
        else:
            log_odds -= delta
    posterior_bps = log_odds_to_bps(log_odds)

    smoking_gun = any(
        o.is_smoking_gun and o.direction is ObservationDirection.SUPPORTS_MALICIOUS
        for o in cited
    )
    exculpatory = any(
        o.is_exculpatory and o.direction is ObservationDirection.SUPPORTS_BENIGN
        for o in cited
    )
    if smoking_gun and not exculpatory:
        posterior_bps = max(posterior_bps, SMOKING_GUN_POSTERIOR_BPS)
    elif exculpatory and not smoking_gun:
        posterior_bps = min(posterior_bps, EXCULPATORY_POSTERIOR_BPS)

    return ScoreResult(
        prior_bps=prior_bps,
        posterior_bps=posterior_bps,
        confidence_bps=confidence_for(posterior_bps),
        verdict=verdict_for(posterior_bps),
        counted_ids=frozenset(o.id for o in by_tactic.values()),
        smoking_gun=smoking_gun,
        exculpatory=exculpatory,
    )
