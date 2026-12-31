"""Metric maths for comparing triage verdicts to ground truth."""

from __future__ import annotations

from dataclasses import dataclass

from tracecat.cases.enums import CaseVerdict
from tracecat.triage.constants import (
    BPS_SCALE,
    MALICIOUS_THRESHOLD_BPS,
    SUSPICIOUS_THRESHOLD_BPS,
    VERDICT_BENIGN,
    VERDICT_MALICIOUS,
    VERDICT_SUSPICIOUS,
    VERDICT_UNDECIDED,
)
from tracecat.triage.engine import confidence_for
from tracecat.triage.enums import TriageStatus

from .scenarios import GroundTruth

CALIBRATION_EDGES_BPS: tuple[int, ...] = (
    0,
    100,
    500,
    1_000,
    2_500,
    5_000,
    7_500,
    9_000,
    9_900,
    BPS_SCALE,
)
"""Posterior bucket edges; the engine's thresholds are all on an edge."""

ESCALATED_VERDICTS: frozenset[CaseVerdict] = frozenset(
    {VERDICT_MALICIOUS, VERDICT_SUSPICIOUS}
)
"""Verdicts that hand the case to an analyst instead of closing or parking it."""


@dataclass(frozen=True, slots=True)
class CaseResult:
    """What triage left on one seeded case."""

    key: str
    case_id: str | None = None
    short_id: str | None = None
    verdict: CaseVerdict | None = None
    confidence_bps: int | None = None
    posterior_bps: int | None = None
    status: TriageStatus | None = None
    malicious_evidence: bool = False
    """Whether a counted fact supports a malicious hypothesis."""
    benign_evidence: bool = False
    """Whether a counted fact supports a benign hypothesis."""
    benign_covered: bool = True
    """Whether every malicious hypothesis on the case was tested."""

    @property
    def triaged(self) -> bool:
        return self.status == TriageStatus.COMPLETED


@dataclass(frozen=True, slots=True)
class ScenarioRow:
    truth: GroundTruth
    result: CaseResult
    correct: bool
    verdict: CaseVerdict | None = None
    """The scored verdict: the case's, or one re-derived from the posterior."""
    confidence_bps: int | None = None
    """Confidence in ``verdict``: stored, or re-derived along with it."""


@dataclass(frozen=True, slots=True)
class EvalReport:
    rows: list[ScenarioRow]
    total: int
    triaged: int
    correct: int
    true_positives: int
    false_positives: int
    false_negatives: int
    benign_calls: int
    """Cases called benign, which is what auto-close acts on."""
    benign_misses: int
    """Cases called benign that are actually malicious."""
    accuracy_bps: int | None
    precision_bps: int | None
    recall_bps: int | None
    mean_confidence_bps: int | None
    false_positive_rate_bps: int | None
    """Cases called malicious over the cases that are not malicious."""
    always_escalate_accuracy_bps: int | None
    """Accuracy of calling every case a true positive: the baseline to beat."""
    benign_cases: int
    """Scenarios whose expected verdict is benign."""
    benign_unknown: int
    """Benign scenarios triage left unknown."""
    benign_unknown_bps: int | None
    malicious_cases: int = 0
    """Scenarios whose expected verdict is malicious."""
    escalated: int = 0
    """Cases called true positive or suspicious: what an analyst is handed."""
    escalated_malicious: int = 0
    escalated_benign: int = 0
    """Benign scenarios called true positive or suspicious."""
    escalation_recall_bps: int | None = None
    """Malicious scenarios escalated over all malicious scenarios."""
    escalation_precision_bps: int | None = None
    """Escalated cases that are malicious over all escalated cases."""
    escalated_benign_bps: int | None = None
    brier_bps: int | None = None
    """Mean squared error of the posterior against the 0/1 answer, times
    10000, over triaged cases whose answer is malicious or benign. Lower is
    better; always answering 50% scores 2500."""


def ratio_bps(numerator: int, denominator: int) -> int | None:
    if denominator == 0:
        return None
    return round(numerator * BPS_SCALE / denominator)


def verdict_at(
    posterior_bps: int,
    benign_threshold_bps: int,
    *,
    malicious_evidence: bool,
    benign_evidence: bool,
    benign_covered: bool = True,
) -> CaseVerdict:
    """The engine's ``verdict_for`` with the benign threshold as a parameter."""
    if posterior_bps >= MALICIOUS_THRESHOLD_BPS:
        return VERDICT_MALICIOUS if malicious_evidence else VERDICT_UNDECIDED
    if posterior_bps <= benign_threshold_bps:
        if benign_evidence and benign_covered:
            return VERDICT_BENIGN
        return VERDICT_UNDECIDED
    if posterior_bps >= SUSPICIOUS_THRESHOLD_BPS:
        return VERDICT_SUSPICIOUS
    return VERDICT_UNDECIDED


def _scored_verdict(
    result: CaseResult, benign_threshold_bps: int | None
) -> CaseVerdict | None:
    if not result.triaged:
        return None
    if benign_threshold_bps is None:
        return result.verdict
    if result.posterior_bps is None:
        return None
    return verdict_at(
        result.posterior_bps,
        benign_threshold_bps,
        malicious_evidence=result.malicious_evidence,
        benign_evidence=result.benign_evidence,
        benign_covered=result.benign_covered,
    )


def _scored_confidence(
    result: CaseResult, verdict: CaseVerdict | None, rederived: bool
) -> int | None:
    """Confidence in the scored verdict; none when undecided or not triaged."""
    if not result.triaged:
        return None
    if not rederived:
        return result.confidence_bps
    if result.posterior_bps is None or verdict is None:
        return None
    return confidence_for(result.posterior_bps, verdict)


def brier_bps(truths: list[GroundTruth], results: dict[str, CaseResult]) -> int | None:
    """Mean squared error of the posteriors against the 0/1 answers, times 10000.

    Covers triaged cases with a posterior whose answer is malicious or benign.
    """
    errors: list[float] = []
    for truth in truths:
        result = results.get(truth.key)
        if result is None or not result.triaged or result.posterior_bps is None:
            continue
        if truth.expected_verdict not in (VERDICT_MALICIOUS, VERDICT_BENIGN):
            continue
        answer = 1.0 if truth.expected_verdict == VERDICT_MALICIOUS else 0.0
        errors.append((result.posterior_bps / BPS_SCALE - answer) ** 2)
    if not errors:
        return None
    return round(sum(errors) / len(errors) * BPS_SCALE)


def evaluate(
    truths: list[GroundTruth],
    results: dict[str, CaseResult],
    benign_threshold_bps: int | None = None,
) -> EvalReport:
    """Score every scenario; a case that was not seeded or triaged is wrong.

    Precision and recall treat the malicious verdict as the positive class.
    The escalation figures also count a suspicious verdict as a positive.
    Accuracy divides by all scenarios so skipped cases cannot inflate it.

    With ``benign_threshold_bps`` the verdict is re-derived from each stored
    posterior instead of read from the case, so one run can be scored at
    several thresholds. The posteriors themselves are not re-run.
    """
    rows: list[ScenarioRow] = []
    tp = fp = fn = benign_calls = benign_misses = 0
    negatives = escalate_correct = benign_cases = benign_unknown = 0
    malicious_cases = escalated = escalated_malicious = escalated_benign = 0
    confidences: list[int] = []
    for truth in truths:
        result = results.get(truth.key) or CaseResult(key=truth.key)
        verdict = _scored_verdict(result, benign_threshold_bps)
        correct = verdict is not None and verdict in truth.acceptable_verdicts
        predicted_malicious = verdict == VERDICT_MALICIOUS
        actually_malicious = truth.expected_verdict == VERDICT_MALICIOUS
        tp += predicted_malicious and actually_malicious
        fp += predicted_malicious and not actually_malicious
        fn += actually_malicious and not predicted_malicious
        benign_calls += verdict == VERDICT_BENIGN
        benign_misses += verdict == VERDICT_BENIGN and actually_malicious
        negatives += not actually_malicious
        escalate_correct += VERDICT_MALICIOUS in truth.acceptable_verdicts
        is_escalated = verdict in ESCALATED_VERDICTS
        malicious_cases += actually_malicious
        escalated += is_escalated
        escalated_malicious += is_escalated and actually_malicious
        if truth.expected_verdict == VERDICT_BENIGN:
            benign_cases += 1
            benign_unknown += verdict == VERDICT_UNDECIDED
            escalated_benign += is_escalated
        confidence = _scored_confidence(
            result, verdict, rederived=benign_threshold_bps is not None
        )
        if confidence is not None:
            confidences.append(confidence)
        rows.append(
            ScenarioRow(
                truth=truth,
                result=result,
                correct=correct,
                verdict=verdict,
                confidence_bps=confidence,
            )
        )
    correct_count = sum(row.correct for row in rows)
    return EvalReport(
        rows=rows,
        total=len(rows),
        triaged=sum(row.result.triaged for row in rows),
        correct=correct_count,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        benign_calls=benign_calls,
        benign_misses=benign_misses,
        accuracy_bps=ratio_bps(correct_count, len(rows)),
        precision_bps=ratio_bps(tp, tp + fp),
        recall_bps=ratio_bps(tp, tp + fn),
        mean_confidence_bps=ratio_bps(sum(confidences), len(confidences) * BPS_SCALE),
        false_positive_rate_bps=ratio_bps(fp, negatives),
        always_escalate_accuracy_bps=ratio_bps(escalate_correct, len(rows)),
        benign_cases=benign_cases,
        benign_unknown=benign_unknown,
        benign_unknown_bps=ratio_bps(benign_unknown, benign_cases),
        malicious_cases=malicious_cases,
        escalated=escalated,
        escalated_malicious=escalated_malicious,
        escalated_benign=escalated_benign,
        escalation_recall_bps=ratio_bps(escalated_malicious, malicious_cases),
        escalation_precision_bps=ratio_bps(escalated_malicious, escalated),
        escalated_benign_bps=ratio_bps(escalated_benign, benign_cases),
        brier_bps=brier_bps(truths, results),
    )


@dataclass(frozen=True, slots=True)
class CalibrationBucket:
    low_bps: int
    high_bps: int
    """Exclusive, except in the last bucket."""
    count: int
    malicious: int
    malicious_fraction_bps: int | None
    mean_posterior_bps: int | None


def calibration(
    truths: list[GroundTruth],
    results: dict[str, CaseResult],
    edges_bps: tuple[int, ...] = CALIBRATION_EDGES_BPS,
) -> list[CalibrationBucket]:
    """Group triaged cases by posterior and count how many are malicious.

    A calibrated engine has ``malicious_fraction_bps`` close to
    ``mean_posterior_bps`` in every bucket. Scenarios whose answer is neither
    malicious nor benign are left out.
    """
    scored: list[tuple[int, bool]] = []
    for truth in truths:
        result = results.get(truth.key)
        if result is None or not result.triaged or result.posterior_bps is None:
            continue
        if truth.expected_verdict not in (VERDICT_MALICIOUS, VERDICT_BENIGN):
            continue
        scored.append(
            (result.posterior_bps, truth.expected_verdict == VERDICT_MALICIOUS)
        )
    buckets: list[CalibrationBucket] = []
    last = len(edges_bps) - 2
    for index, (low, high) in enumerate(zip(edges_bps, edges_bps[1:], strict=False)):
        members = [
            (posterior, malicious)
            for posterior, malicious in scored
            if low <= posterior < high or (index == last and posterior == high)
        ]
        malicious_count = sum(malicious for _, malicious in members)
        buckets.append(
            CalibrationBucket(
                low_bps=low,
                high_bps=high,
                count=len(members),
                malicious=malicious_count,
                malicious_fraction_bps=ratio_bps(malicious_count, len(members)),
                mean_posterior_bps=ratio_bps(
                    sum(posterior for posterior, _ in members),
                    len(members) * BPS_SCALE,
                ),
            )
        )
    return buckets


def _pct(bps: int | None) -> str:
    return "n/a" if bps is None else f"{bps / 100:.1f}%"


def _brier(bps: int | None) -> str:
    return "n/a" if bps is None else f"{bps / BPS_SCALE:.4f}"


def _table(table: list[tuple[str, ...]]) -> list[str]:
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    return [
        "  ".join(
            cell.ljust(width) for cell, width in zip(line, widths, strict=True)
        ).rstrip()
        for line in table
    ]


def format_calibration(buckets: list[CalibrationBucket]) -> str:
    table: list[tuple[str, ...]] = [
        ("posterior", "cases", "malicious", "actual", "mean posterior")
    ]
    for index, bucket in enumerate(buckets):
        closing = "]" if index == len(buckets) - 1 else ")"
        table.append(
            (
                f"[{_pct(bucket.low_bps)}, {_pct(bucket.high_bps)}{closing}",
                str(bucket.count),
                str(bucket.malicious),
                _pct(bucket.malicious_fraction_bps),
                _pct(bucket.mean_posterior_bps),
            )
        )
    return "\n".join(["calibration (triaged cases with a posterior):", *_table(table)])


def format_thresholds(reports: dict[int, EvalReport]) -> str:
    """One line per benign threshold, all from the same stored posteriors."""
    table: list[tuple[str, ...]] = [
        (
            "benign <=",
            "accuracy",
            "precision",
            "recall",
            "called benign",
            "of which malicious",
            "benign left unknown",
            "false-positive rate",
            "escalation recall",
            "escalation precision",
            "benign escalated",
            "mean confidence",
        )
    ]
    for threshold_bps, report in sorted(reports.items()):
        table.append(
            (
                f"{threshold_bps} bps",
                _pct(report.accuracy_bps),
                _pct(report.precision_bps),
                _pct(report.recall_bps),
                str(report.benign_calls),
                str(report.benign_misses),
                _pct(report.benign_unknown_bps),
                _pct(report.false_positive_rate_bps),
                _pct(report.escalation_recall_bps),
                _pct(report.escalation_precision_bps),
                str(report.escalated_benign),
                _pct(report.mean_confidence_bps),
            )
        )
    return "\n".join(["verdicts re-derived from posteriors:", *_table(table)])


def format_report(report: EvalReport) -> str:
    lines = [
        f"scenarios: {report.total}  triaged: {report.triaged}  "
        f"correct: {report.correct}",
        f"accuracy: {_pct(report.accuracy_bps)}  "
        f"precision: {_pct(report.precision_bps)}  "
        f"recall: {_pct(report.recall_bps)}  "
        f"mean confidence: {_pct(report.mean_confidence_bps)}",
        f"malicious class: tp={report.true_positives} fp={report.false_positives} "
        f"fn={report.false_negatives}  called benign: {report.benign_calls} "
        f"(actually malicious: {report.benign_misses})",
        f"false-positive rate: {_pct(report.false_positive_rate_bps)}  "
        f"always-escalate baseline accuracy: "
        f"{_pct(report.always_escalate_accuracy_bps)}  "
        f"Brier score: {_brier(report.brier_bps)}",
        f"benign cases left unknown: {report.benign_unknown}/{report.benign_cases} "
        f"({_pct(report.benign_unknown_bps)})",
        f"escalated (true positive or suspicious): {report.escalated}  "
        f"escalation recall: {report.escalated_malicious}/{report.malicious_cases} "
        f"({_pct(report.escalation_recall_bps)})  "
        f"escalation precision: {_pct(report.escalation_precision_bps)}  "
        f"benign escalated: {report.escalated_benign}/{report.benign_cases} "
        f"({_pct(report.escalated_benign_bps)})",
        "",
    ]
    table: list[tuple[str, ...]] = [
        ("scenario", "archetype", "case", "expected", "verdict", "post", "conf", "ok")
    ]
    for row in report.rows:
        result = row.result
        verdict = row.verdict or result.verdict
        table.append(
            (
                row.truth.scenario_id,
                row.truth.archetype,
                result.short_id or "-",
                row.truth.expected_verdict.value,
                verdict.value if verdict else "-",
                _pct(result.posterior_bps),
                _pct(row.confidence_bps),
                "yes" if row.correct else "no",
            )
        )
    lines.extend(_table(table))
    return "\n".join(lines)
