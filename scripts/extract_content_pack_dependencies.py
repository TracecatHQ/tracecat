#!/usr/bin/env python3
"""Extract and verify built-in content pack workflow connection dependencies.

Usage:
    uv run python scripts/extract_content_pack_dependencies.py --check
    uv run python scripts/extract_content_pack_dependencies.py --write
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from tracecat.content_pack.dependencies import analyze_content_pack_workflows
from tracecat.content_pack.manifest import MANIFEST_PATH, load_manifest


def _update_manifest_requires(
    manifest_path: Path, expected_by_alias: dict[str, list[str]]
) -> bool:
    """Update ``requires`` lists in ``manifest.yml`` while preserving formatting."""
    original = manifest_path.read_text(encoding="utf-8")
    raw = yaml.safe_load(original)
    changed = False
    for entry in raw.get("workflows") or []:
        alias = entry.get("alias")
        if (
            alias in expected_by_alias
            and entry.get("requires") != expected_by_alias[alias]
        ):
            entry["requires"] = expected_by_alias[alias]
            changed = True
    if not changed:
        return False
    manifest_path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract or verify content-pack workflow connection dependencies."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify committed manifest requires match derived dependencies (default).",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Rewrite manifest.yml workflow requires lists from derived dependencies.",
    )
    args = parser.parse_args(argv)

    manifest = load_manifest()
    reports = analyze_content_pack_workflows(manifest)

    if args.write:
        structural_errors = [
            err
            for report in reports.values()
            for err in report.errors
            if "undeclared" not in err
            and "not derived" not in err
            and "requires drift" not in err
        ]
        if structural_errors:
            for err in structural_errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        expected = {
            alias: report.expected_requires for alias, report in reports.items()
        }
        updated = _update_manifest_requires(MANIFEST_PATH, expected)
        if updated:
            print(f"Updated workflow requires in {MANIFEST_PATH}")
        else:
            print("Content pack workflow dependencies are already up to date.")
        return 0

    all_errors = [err for report in reports.values() for err in report.errors]
    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"Content pack workflow dependencies OK ({len(reports)} workflows verified).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
