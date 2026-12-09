#!/usr/bin/env python3
"""Deterministically partition pytest unit test files across CI shards.

Uses greedy longest-processing-time-first (LPT) bin packing so each shard
receives a balanced mix of files by estimated runtime (file byte size scaled to
estimated worker-seconds, overridden with measured CI runtimes for the heaviest
modules).

Stdlib only so it can run with `uv run --no-sync python` without extra deps.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from fnmatch import fnmatch
from pathlib import Path
from typing import Final

DEFAULT_ROOT: Final[Path] = Path("tests/unit")

# Empirically, non-sandbox `tests/unit` averages ~5 KB per worker-second in CI
# (~13.5 MB across ~2,595 worker-seconds). Scaling file byte size into the same
# approximate unit as the measured overrides below keeps both signals aligned.
BYTES_PER_SECOND: Final[float] = 5_000.0
MIN_FILE_WEIGHT: Final[float] = 1.0

# Matches pytest's default `norecursedirs` (plus `__pycache__` and dot-dirs).
IGNORED_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        "__pycache__",
        "_darcs",
        "build",
        "CVS",
        "dist",
        "node_modules",
        "venv",
        "{arch}",
    }
)

# Measured CI durations (seconds) for the heaviest `tests/unit` modules so LPT
# bin packing spreads them across separate shards instead of piling them up.
KNOWN_HEAVY_FILE_WEIGHTS: Final[Mapping[str, float]] = {
    "test_db_roles.py": 182.0,
    "test_agent_preset_service.py": 102.0,
    "test_workspace_sync_acceptance_contract.py": 78.0,
    "test_mcp_integrations.py": 52.0,
    "test_managed_resources_rollout.py": 45.0,
    "test_tables_service.py": 42.0,
    "test_skill_service.py": 39.0,
    "test_managed_resources_locks.py": 35.0,
    "test_bitbucket_guarded_push.py": 34.0,
}


def is_pytest_test_file(filename: str) -> bool:
    """Return True if *filename* matches pytest's default test-file globs."""
    return fnmatch(filename, "test_*.py") or fnmatch(filename, "*_test.py")


def _is_ignored_dir(dirname: str) -> bool:
    return (
        dirname.startswith(".")
        or dirname.endswith(".egg")
        or dirname in IGNORED_DIR_NAMES
    )


def discover_test_files(
    root: Path,
    excludes: Sequence[Path] = (),
) -> list[Path]:
    """Discover pytest test files under *root*, minus any explicitly excluded paths.

    Raises ValueError if *root* is not a directory or if any excluded path does
    not match a discovered test file under *root*.
    """
    if not root.is_dir():
        raise ValueError(f"Test root does not exist or is not a directory: {root}")

    discovered: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _is_ignored_dir(d))
        current_dir = Path(dirpath)
        for filename in sorted(filenames):
            if is_pytest_test_file(filename):
                discovered.append(current_dir / filename)

    resolved_excludes: dict[Path, Path] = {}
    for exclude in excludes:
        resolved_excludes[exclude.resolve()] = exclude

    matched_excludes: set[Path] = set()
    remaining: list[Path] = []
    for path in discovered:
        resolved = path.resolve()
        if resolved in resolved_excludes:
            matched_excludes.add(resolved)
            continue
        remaining.append(path)

    unmatched = [
        raw
        for resolved, raw in resolved_excludes.items()
        if resolved not in matched_excludes
    ]
    if unmatched:
        formatted = ", ".join(str(p) for p in unmatched)
        raise ValueError(
            f"Excluded path(s) did not match any discovered test file under {root}: "
            f"{formatted}"
        )

    return sorted(remaining, key=lambda p: p.as_posix())


def estimate_file_weight(
    path: Path,
    *,
    root: Path,
    weight_overrides: Mapping[str, float] = KNOWN_HEAVY_FILE_WEIGHTS,
) -> float:
    """Estimate a test file's relative runtime weight for LPT bin packing."""
    rel_posix = path.relative_to(root).as_posix()
    override = weight_overrides.get(rel_posix)
    if override is None:
        override = weight_overrides.get(path.as_posix())
    if override is not None:
        if override <= 0:
            raise ValueError(f"Weight override must be positive for {rel_posix}")
        return float(override)
    return max(MIN_FILE_WEIGHT, path.stat().st_size / BYTES_PER_SECOND)


def partition_files(
    files: Sequence[Path],
    num_shards: int,
    *,
    root: Path,
    weight_overrides: Mapping[str, float] = KNOWN_HEAVY_FILE_WEIGHTS,
) -> list[list[Path]]:
    """Partition *files* into *num_shards* balanced, deterministic shards via LPT."""
    if num_shards < 1:
        raise ValueError(f"--num-shards must be >= 1, got {num_shards}")

    weighted = [
        (
            estimate_file_weight(path, root=root, weight_overrides=weight_overrides),
            path.relative_to(root).as_posix(),
            path,
        )
        for path in files
    ]
    weighted.sort(key=lambda item: (-item[0], item[1]))

    shard_weights = [0.0] * num_shards
    shards: list[list[Path]] = [[] for _ in range(num_shards)]

    for weight, _, path in weighted:
        target = min(
            range(num_shards),
            key=lambda idx: (shard_weights[idx], len(shards[idx]), idx),
        )
        shards[target].append(path)
        shard_weights[target] += weight

    return [sorted(shard, key=lambda p: p.as_posix()) for shard in shards]


def select_shard(
    *,
    root: Path,
    shard_index: int,
    num_shards: int,
    excludes: Sequence[Path] = (),
    weight_overrides: Mapping[str, float] = KNOWN_HEAVY_FILE_WEIGHTS,
) -> list[Path]:
    """Discover, partition, and return the 1-based *shard_index* slice of test files."""
    if num_shards < 1:
        raise ValueError(f"--num-shards must be >= 1, got {num_shards}")
    if not (1 <= shard_index <= num_shards):
        raise ValueError(
            f"--shard-index must be between 1 and {num_shards}, got {shard_index}"
        )

    files = discover_test_files(root, excludes=excludes)
    shards = partition_files(
        files,
        num_shards,
        root=root,
        weight_overrides=weight_overrides,
    )
    selected = shards[shard_index - 1]
    if not selected:
        raise ValueError(
            f"Shard {shard_index}/{num_shards} is empty "
            f"(only {len(files)} test file(s) discovered under {root})"
        )
    return selected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministically partition pytest test files across CI shards."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="Root directory to search for pytest test files (default: tests/unit).",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        required=True,
        help="1-based shard index to emit (1..--num-shards).",
    )
    parser.add_argument(
        "--num-shards",
        type=int,
        required=True,
        help="Total number of shards (>= 1).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        type=Path,
        default=[],
        help="Test file path to exclude (repeatable).",
    )
    parser.add_argument(
        "--null",
        action="store_true",
        help="Separate output paths with NUL bytes instead of newlines.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        selected = select_shard(
            root=args.root,
            shard_index=args.shard_index,
            num_shards=args.num_shards,
            excludes=args.exclude,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    separator = "\0" if args.null else "\n"
    sys.stdout.write("".join(f"{path.as_posix()}{separator}" for path in selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
