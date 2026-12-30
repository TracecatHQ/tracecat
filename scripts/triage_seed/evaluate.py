"""Compare triage results on seeded cases to the local answer key.

Usage: uv run python -m scripts.triage_seed.evaluate --workspace <id> [--limit N]
"""

from __future__ import annotations

import argparse
import sys

from .client import (
    ApiSettings,
    SeedEnvironmentError,
    TracecatClient,
    ensure_not_production,
)
from .metrics import CaseResult, evaluate, format_report
from .scenarios import load_ground_truth, load_scenarios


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
            verdict=case.verdict,
            confidence_bps=triage.confidence_bps if triage else None,
            status=triage.status if triage else None,
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace ID")
    parser.add_argument("--limit", type=int, default=None, help="Same N as the seed")
    parser.add_argument("--api-url", default=None, help="Public API base URL")
    args = parser.parse_args()

    try:
        ensure_not_production()
    except SeedEnvironmentError as exc:
        print(exc, file=sys.stderr)
        return 2

    keys = [scenario.key for scenario in load_scenarios()[: args.limit]]
    truth_by_key = load_ground_truth()
    settings = ApiSettings.from_env(workspace_id=args.workspace, api_url=args.api_url)
    with TracecatClient(settings) as client:
        client.login()
        results = collect_results(client, keys)
    report = evaluate([truth_by_key[key] for key in keys], results)
    print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
