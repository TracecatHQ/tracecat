"""Metric maths for comparing triage verdicts to ground truth."""

from __future__ import annotations

from dataclasses import dataclass

from tracecat.cases.enums import CaseVerdict
from tracecat.triage.constants import BPS_SCALE, VERDICT_MALICIOUS
from tracecat.triage.enums import TriageStatus

from .scenarios import GroundTruth


@dataclass(frozen=True, slots=True)
class CaseResult:
    """What triage left on one seeded case."""

    key: str
    case_id: str | None = None
    short_id: str | None = None
    verdict: CaseVerdict | None = None
    confidence_bps: int | None = None
    status: TriageStatus | None = None

    @property
    def triaged(self) -> bool:
        return self.status == TriageStatus.COMPLETED


@dataclass(frozen=True, slots=True)
class ScenarioRow:
    truth: GroundTruth
    result: CaseResult
    correct: bool


@dataclass(frozen=True, slots=True)
class EvalReport:
    rows: list[ScenarioRow]
    total: int
    triaged: int
    correct: int
    true_positives: int
    false_positives: int
    false_negatives: int
    accuracy_bps: int | None
    precision_bps: int | None
    recall_bps: int | None
    mean_confidence_bps: int | None


def ratio_bps(numerator: int, denominator: int) -> int | None:
    if denominator == 0:
        return None
    return round(numerator * BPS_SCALE / denominator)


def evaluate(truths: list[GroundTruth], results: dict[str, CaseResult]) -> EvalReport:
    """Score every scenario; a case that was not seeded or triaged is wrong.

    Precision and recall treat the malicious verdict as the positive class.
    Accuracy divides by all scenarios so skipped cases cannot inflate it.
    """
    rows: list[ScenarioRow] = []
    tp = fp = fn = 0
    confidences: list[int] = []
    for truth in truths:
        result = results.get(truth.key) or CaseResult(key=truth.key)
        verdict = result.verdict if result.triaged else None
        correct = verdict is not None and verdict in truth.acceptable_verdicts
        predicted_malicious = verdict == VERDICT_MALICIOUS
        actually_malicious = truth.expected_verdict == VERDICT_MALICIOUS
        tp += predicted_malicious and actually_malicious
        fp += predicted_malicious and not actually_malicious
        fn += actually_malicious and not predicted_malicious
        if result.triaged and result.confidence_bps is not None:
            confidences.append(result.confidence_bps)
        rows.append(ScenarioRow(truth=truth, result=result, correct=correct))
    correct_count = sum(row.correct for row in rows)
    return EvalReport(
        rows=rows,
        total=len(rows),
        triaged=sum(row.result.triaged for row in rows),
        correct=correct_count,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        accuracy_bps=ratio_bps(correct_count, len(rows)),
        precision_bps=ratio_bps(tp, tp + fp),
        recall_bps=ratio_bps(tp, tp + fn),
        mean_confidence_bps=ratio_bps(sum(confidences), len(confidences) * BPS_SCALE),
    )


def _pct(bps: int | None) -> str:
    return "n/a" if bps is None else f"{bps / 100:.1f}%"


def format_report(report: EvalReport) -> str:
    lines = [
        f"scenarios: {report.total}  triaged: {report.triaged}  "
        f"correct: {report.correct}",
        f"accuracy: {_pct(report.accuracy_bps)}  "
        f"precision: {_pct(report.precision_bps)}  "
        f"recall: {_pct(report.recall_bps)}  "
        f"mean confidence: {_pct(report.mean_confidence_bps)}",
        f"malicious class: tp={report.true_positives} fp={report.false_positives} "
        f"fn={report.false_negatives}",
        "",
    ]
    header = ("scenario", "archetype", "case", "expected", "verdict", "conf", "ok")
    table = [header]
    for row in report.rows:
        result = row.result
        table.append(
            (
                row.truth.scenario_id,
                row.truth.archetype,
                result.short_id or "-",
                row.truth.expected_verdict.value,
                result.verdict.value if result.verdict else "-",
                _pct(result.confidence_bps),
                "yes" if row.correct else "no",
            )
        )
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    lines.extend(
        "  ".join(
            cell.ljust(width) for cell, width in zip(line, widths, strict=True)
        ).rstrip()
        for line in table
    )
    return "\n".join(lines)
