#!/usr/bin/env python3
"""Validate the built-in content pack against release CI rules and baseline."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from tracecat.content_pack.manifest import MANIFEST_PATH, SKILLS_DIR
from tracecat.content_pack.release_checks import (
    DEFAULT_TEMPLATES_DIR,
    RELEASED_MANIFEST_PATH,
    WORKFLOWS_DIR,
    check_shipped_content_pack,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Check the built-in content pack manifest, skills, workflows, and "
            "presets against release-safety rules and the committed baseline."
        )
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=MANIFEST_PATH,
        help="Path to the candidate content pack manifest.yml.",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=RELEASED_MANIFEST_PATH,
        help="Path to the committed released baseline manifest YAML.",
    )
    parser.add_argument(
        "--skills-dir",
        type=Path,
        default=SKILLS_DIR,
        help="Directory containing <slug>/SKILL.md files for pack skills.",
    )
    parser.add_argument(
        "--workflows-dir",
        type=Path,
        default=WORKFLOWS_DIR,
        help="Directory containing built-in pack workflow YAML files, if any.",
    )
    parser.add_argument(
        "--templates-dir",
        type=Path,
        default=DEFAULT_TEMPLATES_DIR,
        help="Registry YAML templates directory used for action connection derivation.",
    )
    parser.add_argument(
        "--no-udfs",
        action="store_true",
        help="Skip inspecting Python registry UDFs (template + namespace checks only).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for built-in content pack release checks."""
    args = _build_parser().parse_args(argv)
    current, baseline, violations = check_shipped_content_pack(
        manifest_path=args.manifest,
        baseline_path=args.baseline,
        skills_dir=args.skills_dir,
        workflows_dir=args.workflows_dir,
        templates_dir=args.templates_dir,
        include_udfs=not args.no_udfs,
    )
    if violations:
        print(
            f"Content pack release check failed with {len(violations)} violation(s):",
            file=sys.stderr,
        )
        for violation in violations:
            print(f"  - {violation}", file=sys.stderr)
        if any(
            "content_sha" in v.message or "content digest" in v.message
            for v in violations
        ):
            print(
                "\nTo refresh '# content_sha:' in tracecat/content_pack/released_manifest.yml "
                "when updating the baseline, run:\n"
                '  uv run python -c "from tracecat.content_pack.manifest import load_manifest; '
                "from tracecat.content_pack.snapshot import compute_content_pack_sha; "
                "print(f'# content_sha: {compute_content_pack_sha(load_manifest())}')\"",
                file=sys.stderr,
            )
        return 1

    current_version = current.version if current is not None else "unknown"
    baseline_version = baseline.version if baseline is not None else "unknown"
    print(
        f"Content pack release check passed "
        f"(version {current_version} vs baseline {baseline_version})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
