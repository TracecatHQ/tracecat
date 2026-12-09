"""Regression checks for signal handling in the production UI Dockerfile."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _stage_block(text: str, stage_name: str) -> str:
    """Return the Dockerfile lines belonging to a named build stage."""
    lines = text.splitlines()
    start: int | None = None
    for idx, line in enumerate(lines):
        if re.match(rf"^FROM\s+.*\s+AS\s+{re.escape(stage_name)}\s*$", line):
            start = idx + 1
            continue
        if start is not None and re.match(r"^FROM\s+", line):
            return "\n".join(lines[start:idx])
    assert start is not None, f"Stage {stage_name!r} not found"
    return "\n".join(lines[start:])


def test_frontend_prod_dockerfile_execs_node_with_hostname_override() -> None:
    """The production UI CMD execs node as PID 1 so SIGTERM stops it promptly."""
    text = (REPO_ROOT / "frontend" / "Dockerfile.prod").read_text(encoding="utf-8")
    runner = _stage_block(text, "runner")
    cmd_lines = [line for line in runner.splitlines() if line.startswith("CMD ")]
    assert len(cmd_lines) == 1, f"Expected one CMD in runner stage, got {cmd_lines!r}"
    cmd_args = json.loads(cmd_lines[0].removeprefix("CMD ").strip())
    assert cmd_args[:2] == ["sh", "-c"]
    shell_cmd = cmd_args[2]
    assert "HOSTNAME=0.0.0.0" in shell_cmd
    assert re.search(r"\bexec\s+node\s+server\.js\b", shell_cmd), (
        f"Runner CMD must exec node server.js so SIGTERM reaches Node directly: {shell_cmd!r}"
    )
