"""Seed nano-bench cases into a running dev stack.

Usage: uv run python -m scripts.triage_seed --workspace <id> [--limit N]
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
from .scenarios import build_case_create, load_scenarios
from .telemetry import TelemetryStore, upload_telemetry


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace ID")
    parser.add_argument("--limit", type=int, default=None, help="Seed first N only")
    parser.add_argument("--api-url", default=None, help="Public API base URL")
    parser.add_argument(
        "--skip-upload", action="store_true", help="Do not upload telemetry"
    )
    args = parser.parse_args()

    try:
        ensure_not_production()
    except SeedEnvironmentError as exc:
        print(exc, file=sys.stderr)
        return 2

    scenarios = load_scenarios()[: args.limit]
    store = TelemetryStore.from_env()
    if not args.skip_upload:
        uploaded = upload_telemetry(store, scenarios)
        print(f"uploaded {uploaded} telemetry files to {store.base_url}")

    settings = ApiSettings.from_env(workspace_id=args.workspace, api_url=args.api_url)
    created = 0
    with TracecatClient(settings) as client:
        client.login()
        existing = client.seeded_cases()
        for scenario in scenarios:
            if scenario.key in existing:
                continue
            client.create_case(build_case_create(scenario, store.base_url))
            created += 1
    print(f"created {created} cases, {len(scenarios) - created} already present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
