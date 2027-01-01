"""Seed triage eval cases into a running dev stack.

Usage: uv run python -m scripts.triage_seed --workspace <id>
           [--dataset nano-bench|socbench] [--limit N] [--seed S]
"""

from __future__ import annotations

import argparse
import sys

import orjson

from .client import (
    ApiSettings,
    SeedEnvironmentError,
    TracecatClient,
    ensure_not_production,
)
from .datasets import add_dataset_arguments, load_dataset
from .scenarios import CARDS_FILE, build_case_create
from .socbench import DatasetError
from .telemetry import TelemetryStore, upload_telemetry


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Workspace ID")
    add_dataset_arguments(parser)
    parser.add_argument("--api-url", default=None, help="Public API base URL")
    parser.add_argument(
        "--skip-upload", action="store_true", help="Do not upload telemetry"
    )
    parser.add_argument(
        "--no-hypothesis-cards",
        action="store_true",
        help="Turn off hypothesis card search in this workspace before seeding",
    )
    parser.add_argument(
        "--with-cards",
        action="store_true",
        help="Also create the dataset's workspace hypothesis cards (cards.json)",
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
    scenarios = dataset.scenarios
    store = TelemetryStore.from_env(prefix=dataset.prefix)
    if not args.skip_upload:
        uploaded = upload_telemetry(store, scenarios, dataset.data_dir)
        print(f"uploaded {uploaded} telemetry files to {store.base_url}")

    settings = ApiSettings.from_env(workspace_id=args.workspace, api_url=args.api_url)
    created = 0
    with TracecatClient(settings) as client:
        client.login()
        client.disable_past_case_search()
        if args.no_hypothesis_cards:
            client.disable_hypothesis_card_search()
        if args.with_cards:
            cards_file = dataset.data_dir / CARDS_FILE
            if not cards_file.exists():
                print(f"{dataset.name} has no {CARDS_FILE}", file=sys.stderr)
                return 2
            cards = orjson.loads(cards_file.read_bytes())
            print(f"created {client.create_hypothesis_cards(cards)} hypothesis cards")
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
