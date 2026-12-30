"""Deterministic Bayesian scoring for case triage.

Pure functions, no I/O. The agent records facts and weighs them against
hypotheses; this module alone turns those evidence into a posterior, a
verdict and a confidence. Replacing the model means replacing this file and
recomputing from the stored facts and evidence.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.triage.constants import (
    BENIGN_THRESHOLD_BPS,
    BPS_SCALE,
    DEFAULT_SEVERITY_PRIORS_BPS,
    ENGINE_VERSION,
    LEVEL_LIKELIHOOD_RATIOS,
    MALICIOUS_THRESHOLD_BPS,
    MAX_BPS,
    MIN_BPS,
    SUSPICIOUS_THRESHOLD_BPS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
    VERDICT_SUSPICIOUS,
    VERDICT_UNDECIDED,
)
from tracecat.triage.enums import (
    EvidenceDirection,
    EvidenceLevel,
    EvidenceStance,
    HypothesisKind,
    MitreTactic,
)

type TacticSlot = MitreTactic | uuid.UUID
"""What correlated evidence shares: the MITRE tactic of the weighed hypothesis,
or the ID of its root hypothesis when the hypothesis has no tactic."""


@dataclass(frozen=True, slots=True)
class ScoringEvidence:
    """One reading of a fact against a hypothesis, as the engine sees it."""

    id: uuid.UUID
    fact_key: str
    """Identifies the fact within the case: its citation key."""
    hypothesis_kind: HypothesisKind
    stance: EvidenceStance
    level: EvidenceLevel
    slot: TacticSlot
    cited: bool = True
    """False once the fact's cited evidence is gone."""


@dataclass(frozen=True, slots=True)
class ScoreResult:
    prior_bps: int
    posterior_bps: int
    confidence_bps: int | None
    """Probability the verdict is right: the posterior for a malicious verdict,
    its complement for a benign one. None while the engine is undecided
    (unknown or suspicious); ``posterior_bps`` is the chance of malicious."""
    verdict: CaseVerdict
    counted_ids: frozenset[uuid.UUID]
    """Evidence that moved the score: at most one per fact."""
    counted_directions: Mapping[uuid.UUID, EvidenceDirection]
    """Which way each counted evidence row moved the score."""
    engine_version: str = field(default=ENGINE_VERSION)

    @property
    def counted_malicious(self) -> bool:
        return EvidenceDirection.MALICIOUS in self.counted_directions.values()

    @property
    def counted_benign(self) -> bool:
        return EvidenceDirection.BENIGN in self.counted_directions.values()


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


def verdict_for(
    posterior_bps: int,
    *,
    malicious_evidence: bool,
    benign_evidence: bool,
    benign_covered: bool = True,
) -> CaseVerdict:
    """The verdict a posterior gives, given which evidence was counted.

    A decided verdict needs counted evidence on its own side: a posterior that
    sits inside a band on the prior alone, or because of evidence for the
    other side only, stays undecided.

    Benign also needs coverage. Malicious says one attack happened, so strong
    evidence for one is enough. Benign says none did, so every malicious
    hypothesis on the case must have been tested first; ``benign_covered`` is
    False while one has not.
    """
    if posterior_bps >= MALICIOUS_THRESHOLD_BPS:
        return VERDICT_MALICIOUS if malicious_evidence else VERDICT_UNDECIDED
    if posterior_bps <= BENIGN_THRESHOLD_BPS:
        if benign_evidence and benign_covered:
            return VERDICT_BENIGN
        return VERDICT_UNDECIDED
    if posterior_bps >= SUSPICIOUS_THRESHOLD_BPS:
        return VERDICT_SUSPICIOUS
    return VERDICT_UNDECIDED


def confidence_for(posterior_bps: int, verdict: CaseVerdict) -> int | None:
    """Probability that ``verdict`` is right, or None if it is undecided."""
    if verdict is VERDICT_MALICIOUS:
        return posterior_bps
    if verdict is VERDICT_BENIGN:
        return BPS_SCALE - posterior_bps
    return None


def _log_lr(level: EvidenceLevel) -> float:
    return math.log(LEVEL_LIKELIHOOD_RATIOS[level])


_DIRECTION_OF_KIND: Mapping[HypothesisKind, EvidenceDirection] = {
    HypothesisKind.MALICIOUS: EvidenceDirection.MALICIOUS,
    HypothesisKind.BENIGN: EvidenceDirection.BENIGN,
}
_OPPOSITE: Mapping[EvidenceDirection, EvidenceDirection] = {
    EvidenceDirection.MALICIOUS: EvidenceDirection.BENIGN,
    EvidenceDirection.BENIGN: EvidenceDirection.MALICIOUS,
}


@dataclass(frozen=True, slots=True)
class _Edge:
    """A fact may fill a slot in one direction, at this net weight."""

    fact_key: str
    slot: TacticSlot
    weight: float
    evidence_id: uuid.UUID


def _slot_order(slot: TacticSlot) -> str:
    return slot.value if isinstance(slot, MitreTactic) else f"~{slot}"


def _edges(
    evidence: Iterable[ScoringEvidence],
) -> dict[EvidenceDirection, list[_Edge]]:
    """Per direction, the slots each fact could fill and what it would add.

    Only supporting evidence of cited facts move the case score. A fact
    that supports hypotheses on both sides is netted first: it keeps the
    direction of its strongest support, and every weight on that side is
    reduced by its strongest support on the other side.
    """
    # fact -> direction -> slot -> strongest supporting evidence row
    best: dict[
        str, dict[EvidenceDirection, dict[TacticSlot, tuple[float, uuid.UUID]]]
    ] = {}
    for evidence_row in evidence:
        if not evidence_row.cited or evidence_row.stance is not EvidenceStance.SUPPORTS:
            continue
        direction = _DIRECTION_OF_KIND[evidence_row.hypothesis_kind]
        slots = best.setdefault(evidence_row.fact_key, {}).setdefault(direction, {})
        candidate = (_log_lr(evidence_row.level), evidence_row.id)
        current = slots.get(evidence_row.slot)
        # Equal strength keeps the lower ID, so the pick is order independent.
        if (
            current is None
            or candidate[0] > current[0]
            or (candidate[0] == current[0] and str(candidate[1]) < str(current[1]))
        ):
            slots[evidence_row.slot] = candidate

    edges: dict[EvidenceDirection, list[_Edge]] = {
        EvidenceDirection.MALICIOUS: [],
        EvidenceDirection.BENIGN: [],
    }
    for fact_key, by_direction in best.items():
        strongest = {
            direction: max(weight for weight, _ in slots.values())
            for direction, slots in by_direction.items()
        }
        for direction, slots in by_direction.items():
            opposing = strongest.get(_OPPOSITE[direction], 0.0)
            for slot, (weight, evidence_id) in slots.items():
                if (net := weight - opposing) > 0:
                    edges[direction].append(_Edge(fact_key, slot, net, evidence_id))
    return edges


def _max_weight_assignment(weights: Sequence[Sequence[float]]) -> list[int | None]:
    """Assign each row to at most one column, maximizing the total weight.

    Hungarian algorithm on non-negative weights, O(n^3). A row left without a
    positive-weight column gets None.
    """
    row_count = len(weights)
    column_count = len(weights[0]) if weights else 0
    if row_count == 0 or column_count == 0:
        return [None] * row_count
    # Pad to a square so every row can be matched; padding weighs nothing.
    size = max(row_count, column_count)
    top = max(max(row) for row in weights)
    cost = [
        [
            top - weights[r][c] if r < row_count and c < column_count else top
            for c in range(size)
        ]
        for r in range(size)
    ]
    row_potential = [0.0] * (size + 1)
    column_potential = [0.0] * (size + 1)
    matched_row = [0] * (size + 1)  # column -> row, 1-based; 0 means free
    way = [0] * (size + 1)
    for row in range(1, size + 1):
        matched_row[0] = row
        column = 0
        slack = [math.inf] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[column] = True
            current_row = matched_row[column]
            delta = math.inf
            next_column = 0
            for c in range(1, size + 1):
                if used[c]:
                    continue
                reduced = (
                    cost[current_row - 1][c - 1]
                    - row_potential[current_row]
                    - column_potential[c]
                )
                if reduced < slack[c]:
                    slack[c] = reduced
                    way[c] = column
                if slack[c] < delta:
                    delta = slack[c]
                    next_column = c
            for c in range(size + 1):
                if used[c]:
                    row_potential[matched_row[c]] += delta
                    column_potential[c] -= delta
                else:
                    slack[c] -= delta
            column = next_column
            if matched_row[column] == 0:
                break
        while column:
            previous = way[column]
            matched_row[column] = matched_row[previous]
            column = previous
    assignment: list[int | None] = [None] * row_count
    for c in range(1, column_count + 1):
        r = matched_row[c]
        if 1 <= r <= row_count and weights[r - 1][c - 1] > 0:
            assignment[r - 1] = c - 1
    return assignment


def _assign(edges: Sequence[_Edge]) -> list[_Edge]:
    """The edges of the heaviest assignment: one slot per fact, one fact per slot."""
    if not edges:
        return []
    # Sorted inputs make the pick among equal-weight assignments reproducible.
    facts = sorted({edge.fact_key for edge in edges})
    slots = sorted({edge.slot for edge in edges}, key=_slot_order)
    fact_index = {fact: i for i, fact in enumerate(facts)}
    slot_index = {slot: i for i, slot in enumerate(slots)}
    weights = [[0.0] * len(slots) for _ in facts]
    by_cell: dict[tuple[int, int], _Edge] = {}
    for edge in edges:
        cell = (fact_index[edge.fact_key], slot_index[edge.slot])
        weights[cell[0]][cell[1]] = edge.weight
        by_cell[cell] = edge
    return [
        by_cell[(row, column)]
        for row, column in enumerate(_max_weight_assignment(weights))
        if column is not None
    ]


def score(
    prior_bps: int,
    evidence: Iterable[ScoringEvidence],
    *,
    benign_covered: bool = True,
) -> ScoreResult:
    """Combine a prior with weighed facts into a posterior and verdict.

    1. Facts whose citation is gone are ignored.
    2. Only support moves the case score: support for a malicious hypothesis
       raises it and support for a benign hypothesis lowers it, by the log
       likelihood ratio of the level. Refuting and neutral evidence informs
       the hypothesis only.
    3. A fact that supports both sides nets its strongest support on each.
    4. Evidence is correlated within a fact and within a tactic slot, so each
       fact counts once and each slot counts once per direction. Facts are
       assigned to slots by one maximum-weight assignment per direction.
    5. A benign or malicious verdict needs counted evidence on that side.
    6. A benign verdict also needs ``benign_covered``: every malicious
       hypothesis on the case tested. It does not change the posterior.

    The posterior is the prior odds times the likelihood ratios of the counted
    evidence, clamped to ``[MIN_BPS, MAX_BPS]``. It does not depend on
    input order or on IDs, never falls when malicious support is added and
    never rises when benign support is added.
    """
    prior_bps = clamp_bps(prior_bps)
    edges = _edges(evidence)
    counted = {
        direction: _assign(direction_edges)
        for direction, direction_edges in edges.items()
    }

    # Sum in a fixed order so float rounding is reproducible.
    raised = math.fsum(sorted(e.weight for e in counted[EvidenceDirection.MALICIOUS]))
    lowered = math.fsum(sorted(e.weight for e in counted[EvidenceDirection.BENIGN]))
    posterior_bps = log_odds_to_bps(bps_to_log_odds(prior_bps) + raised - lowered)

    counted_directions = {
        edge.evidence_id: direction
        for direction, direction_edges in counted.items()
        for edge in direction_edges
    }
    verdict = verdict_for(
        posterior_bps,
        malicious_evidence=bool(counted[EvidenceDirection.MALICIOUS]),
        benign_evidence=bool(counted[EvidenceDirection.BENIGN]),
        benign_covered=benign_covered,
    )
    return ScoreResult(
        prior_bps=prior_bps,
        posterior_bps=posterior_bps,
        confidence_bps=confidence_for(posterior_bps, verdict),
        verdict=verdict,
        counted_ids=frozenset(counted_directions),
        counted_directions=counted_directions,
    )
