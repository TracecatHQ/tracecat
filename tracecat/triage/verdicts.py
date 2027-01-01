"""From the agent's two-class pick to the case verdict triage saves.

The agent answers only malicious or benign, with a probability. The
workspace's cut-offs decide which case verdict that becomes:

- malicious pick, confidence at or above the malicious cut-off: ``true_positive``
- malicious pick, below it: ``suspicious``
- benign pick, confidence at or above the benign cut-off: ``benign``
- benign pick, below it: ``unknown``
- a pick no cited call backs: ``unknown``

Confidence is the probability of the picked class. Triage never saves
``false_positive``, ``disregard`` or ``test``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tracecat.cases.enums import CaseVerdict
from tracecat.triage.constants import (
    ALWAYS_NEEDS_REVIEW_VERDICT,
    DEFAULT_MIN_CONFIDENCE_BPS,
    DEFAULT_NEEDS_REVIEW_VERDICTS,
    TRIAGE_VERDICTS,
)
from tracecat.triage.enums import TriageClass
from tracecat.triage.schemas import AutoCloseRule, percent


@dataclass(frozen=True, slots=True)
class VerdictMapping:
    """The workspace settings that turn a pick into a saved verdict."""

    malicious_min_confidence_bps: int = DEFAULT_MIN_CONFIDENCE_BPS
    benign_min_confidence_bps: int = DEFAULT_MIN_CONFIDENCE_BPS
    needs_review_verdicts: tuple[CaseVerdict, ...] = DEFAULT_NEEDS_REVIEW_VERDICTS


def map_verdict(
    triage_class: TriageClass,
    confidence_bps: int,
    *,
    supported: bool,
    mapping: VerdictMapping,
) -> CaseVerdict:
    """The case verdict to save for the agent's pick.

    Args:
        triage_class: The agent's pick.
        confidence_bps: Probability of the picked class, in basis points.
        supported: Whether a cited call that read an outside system backs
            the pick.
        mapping: The workspace's cut-offs.
    """
    if not supported:
        return CaseVerdict.UNKNOWN
    match triage_class:
        case TriageClass.MALICIOUS:
            if confidence_bps >= mapping.malicious_min_confidence_bps:
                return CaseVerdict.TRUE_POSITIVE
            return CaseVerdict.SUSPICIOUS
        case TriageClass.BENIGN:
            if confidence_bps >= mapping.benign_min_confidence_bps:
                return CaseVerdict.BENIGN
            return CaseVerdict.UNKNOWN


def needs_review_problems(
    verdicts: Sequence[CaseVerdict], rules: Sequence[AutoCloseRule]
) -> list[str]:
    """Why a needs-review set and the auto-close rules cannot be saved together."""
    problems: list[str] = []
    if outside := [v.value for v in verdicts if v not in TRIAGE_VERDICTS]:
        allowed = ", ".join(v.value for v in TRIAGE_VERDICTS)
        problems.append(
            f"needs_review_verdicts has {', '.join(outside)}, which triage "
            f"never sets; allowed: {allowed}"
        )
    if len(set(verdicts)) != len(verdicts):
        problems.append("needs_review_verdicts lists a verdict more than once")
    if ALWAYS_NEEDS_REVIEW_VERDICT not in verdicts:
        problems.append(
            f"needs_review_verdicts must include {ALWAYS_NEEDS_REVIEW_VERDICT.value}"
        )
    for position, rule in enumerate(rules, start=1):
        if rule.verdict in verdicts:
            problems.append(
                f"auto-close rule {position} ({rule.verdict.value} at "
                f"{percent(rule.min_confidence_bps)}) targets a needs-review "
                "verdict; a needs-review case is never auto-closed"
            )
    return problems


def ordered_verdicts(verdicts: Sequence[CaseVerdict]) -> list[CaseVerdict]:
    """The verdicts in their one stored order."""
    return [verdict for verdict in TRIAGE_VERDICTS if verdict in verdicts]
