"""Datasets the seed and eval commands share."""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import lookalike, socbench
from .scenarios import (
    DATA_DIR,
    GroundTruth,
    SeedScenario,
    load_ground_truth,
    load_scenarios,
)
from .telemetry import DEFAULT_PREFIX


class DatasetName(StrEnum):
    NANO_BENCH = "nano-bench"
    SOCBENCH = "socbench"
    LOOKALIKE = "lookalike"


@dataclass(frozen=True, slots=True)
class SeedDataset:
    name: DatasetName
    prefix: str
    """Folder inside the telemetry bucket."""
    data_dir: Path
    scenarios: list[SeedScenario]
    truths: dict[str, GroundTruth]
    """Answer key by seed key. Read by the eval helper only."""


def add_dataset_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dataset",
        type=DatasetName,
        choices=list(DatasetName),
        default=DatasetName.NANO_BENCH,
        help="Which cases to use (default: nano-bench)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="nano-bench: first N scenarios. socbench: sample size "
        f"(default {socbench.DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=socbench.DEFAULT_SEED,
        help="socbench sampling seed",
    )
    parser.add_argument(
        "--attack-limit",
        type=int,
        default=None,
        help="socbench: attack units in the sample, the rest benign "
        "(default: balanced across benign and each attack type)",
    )
    parser.add_argument(
        "--socbench-path",
        type=Path,
        default=None,
        help="Local benchmark-v0.parquet instead of downloading it",
    )


def load_dataset(args: argparse.Namespace) -> SeedDataset:
    """Resolve the parsed dataset arguments to cases plus their answer key."""
    name: DatasetName = args.dataset
    limit: int | None = args.limit
    if name is DatasetName.NANO_BENCH:
        return SeedDataset(
            name=name,
            prefix=DEFAULT_PREFIX,
            data_dir=DATA_DIR,
            scenarios=load_scenarios()[:limit],
            truths=load_ground_truth(),
        )
    if name is DatasetName.LOOKALIKE:
        return SeedDataset(
            name=name,
            prefix=lookalike.PREFIX,
            data_dir=lookalike.DATA_DIR,
            scenarios=load_scenarios(lookalike.DATA_DIR)[:limit],
            truths=load_ground_truth(lookalike.DATA_DIR),
        )
    local_path: Path | None = args.socbench_path
    if local_path is None and (env := os.environ.get("TRACECAT__SEED_SOCBENCH_PATH")):
        local_path = Path(env)
    data_dir = socbench.prepare(
        limit=socbench.DEFAULT_LIMIT if limit is None else limit,
        seed=args.seed,
        attack_limit=args.attack_limit,
        local_path=local_path,
    )
    return SeedDataset(
        name=name,
        prefix=socbench.PREFIX,
        data_dir=data_dir,
        scenarios=load_scenarios(data_dir),
        truths=load_ground_truth(data_dir),
    )
