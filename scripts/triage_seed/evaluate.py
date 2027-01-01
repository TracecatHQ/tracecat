"""Compare triage results on seeded cases to the local answer key.

Usage: uv run python -m scripts.triage_seed.evaluate --workspace <id>
           [--dataset nano-bench|socbench] [--limit N] [--seed S]
           [--malicious-threshold-bps 2500 5000 7500]
"""

from __future__ import annotations

import argparse
import sys

from tracecat.cases.enums import CaseVerdict
from tracecat.triage.constants import VERDICT_BENIGN, VERDICT_MALICIOUS
from tracecat.triage.enums import TriageClass
from tracecat.triage.schemas import CaseTriageRead

from .client import (
    ApiSettings,
    SeedEnvironmentError,
    TracecatClient,
    ensure_not_production,
)
from .datasets import add_dataset_arguments, load_dataset
from .metrics import (
    CaseResult,
    RunUsage,
    calibration,
    evaluate,
    format_calibration,
    format_report,
    format_thresholds,
    format_usage,
)
from .socbench import DatasetError


def _scored_case_verdict(
    case_verdict: CaseVerdict | None, triage: CaseTriageRead | None
) -> CaseVerdict | None:
    """The verdict to score: the agent's own pick, not the saved case verdict.

    The saved verdict depends on the workspace's cut-offs, so scoring it
    would make accuracy move with a setting.
    """
    if triage is None or triage.triage_class is None:
        return case_verdict
    if triage.triage_class is TriageClass.MALICIOUS:
        return VERDICT_MALICIOUS
    return VERDICT_BENIGN


def collect_results(client: TracecatClient, keys: list[str]) -> dict[str, CaseResult]:
    seeded = client.seeded_cases()
    results: dict[str, CaseResult] = {}
    for key in keys:
        if (case := seeded.get(key)) is None:
            continue
        triage = client.get_triage(case.id)
        results[key] = CaseResult(
            key=key,
            case_id=case.id,
            short_id=case.short_id,
            verdict=_scored_case_verdict(case.verdict, triage),
            confidence_bps=triage.confidence_bps if triage else None,
            p_malicious_bps=triage.p_malicious_bps if triage else None,
            status=triage.status if triage else None,
            usage=_run_usage(triage) if triage else None,
            correction_turns=triage.correction_turns if triage else 0,
            answer_rejected=triage.answer_rejected if triage else False,
        )
    return results


def _run_usage(triage: CaseTriageRead) -> RunUsage:
    usage = triage.usage
    return RunUsage(
        tool_calls=len(triage.tool_calls),
        cited_tool_calls=sum(1 for call in triage.tool_calls if call.cited),
        hypotheses=len(triage.hypotheses),
        input_tokens=usage.input_tokens if usage else None,
        cached_input_tokens=usage.cached_input_tokens if usage else None,
        cache_write_tokens=usage.cache_write_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        final_answer_output_tokens=usage.final_answer_output_tokens if usage else None,
        cost_usd=float(usage.cost_usd)
        if usage and usage.cost_usd is not None
        else None,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace ID")
    add_dataset_arguments(parser)
    parser.add_argument("--api-url", default=None, help="Public API base URL")
    parser.add_argument(
        "--malicious-threshold-bps",
        type=int,
        nargs="+",
        default=[2_500, 5_000, 7_500],
        help="Re-derive verdicts from the stored probabilities: malicious at or "
        "above each threshold, benign below (default: 2500, 5000, 7500)",
    )
    args = parser.parse_args()

    try:
        ensure_not_production()
    except SeedEnvironmentError as exc:
        print(exc, file=sys.stderr)
        return 2

    try:
        dataset = load_dataset(args)
    except DatasetError as exc:
        print(exc, file=sys.stderr)
        return 2
    keys = [scenario.key for scenario in dataset.scenarios]
    truths = [dataset.truths[key] for key in keys]
    settings = ApiSettings.from_env(workspace_id=args.workspace, api_url=args.api_url)
    with TracecatClient(settings) as client:
        client.login()
        results = collect_results(client, keys)
    print(format_report(evaluate(truths, results)))
    print()
    print(format_usage(results))
    print()
    print(format_calibration(calibration(truths, results)))
    print()
    thresholds = sorted(set(args.malicious_threshold_bps))
    print(
        format_thresholds(
            {
                bps: evaluate(truths, results, malicious_threshold_bps=bps)
                for bps in thresholds
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
