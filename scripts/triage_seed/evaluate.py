"""Compare triage results on seeded cases to the local answer key.

Usage: uv run python -m scripts.triage_seed.evaluate --workspace <id>
           [--dataset nano-bench|socbench] [--limit N] [--seed S]
           [--benign-threshold-bps 100 500]
"""

from __future__ import annotations

import argparse
import sys

from tracecat.triage.constants import BENIGN_THRESHOLD_BPS
from tracecat.triage.enums import EvidenceDirection

from .client import (
    ApiSettings,
    SeedEnvironmentError,
    TracecatClient,
    ensure_not_production,
)
from .datasets import add_dataset_arguments, load_dataset
from .metrics import (
    CaseResult,
    calibration,
    evaluate,
    format_calibration,
    format_report,
    format_thresholds,
)
from .socbench import DatasetError


def collect_results(client: TracecatClient, keys: list[str]) -> dict[str, CaseResult]:
    seeded = client.seeded_cases()
    results: dict[str, CaseResult] = {}
    for key in keys:
        if (case := seeded.get(key)) is None:
            continue
        triage = client.get_triage(case.id)
        counted = {
            evidence_row.counted_direction
            for hypothesis in (triage.hypotheses if triage else [])
            for evidence_row in hypothesis.evidence
        }
        results[key] = CaseResult(
            key=key,
            case_id=case.id,
            short_id=case.short_id,
            verdict=case.verdict,
            confidence_bps=triage.confidence_bps if triage else None,
            posterior_bps=triage.posterior_bps if triage else None,
            status=triage.status if triage else None,
            malicious_evidence=EvidenceDirection.MALICIOUS in counted,
            benign_evidence=EvidenceDirection.BENIGN in counted,
            benign_covered=not (triage and triage.untested_malicious),
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace ID")
    add_dataset_arguments(parser)
    parser.add_argument("--api-url", default=None, help="Public API base URL")
    parser.add_argument(
        "--benign-threshold-bps",
        type=int,
        nargs="+",
        default=sorted({100, 500, BENIGN_THRESHOLD_BPS}),
        help="Re-derive verdicts from the stored posteriors at these benign "
        "thresholds (default: 100, 500 and the engine's)",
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
    print(format_calibration(calibration(truths, results)))
    print()
    thresholds = sorted(set(args.benign_threshold_bps))
    print(
        format_thresholds(
            {
                bps: evaluate(truths, results, benign_threshold_bps=bps)
                for bps in thresholds
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
