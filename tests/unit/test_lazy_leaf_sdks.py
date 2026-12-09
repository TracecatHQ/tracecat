"""Regression guards for lazily imported leaf SDKs (ENG-2881)."""

from __future__ import annotations

import subprocess
import sys

import pytest


def _assert_not_loaded(statement: str, forbidden_prefixes: tuple[str, ...]) -> None:
    check = (
        "import sys\n"
        f"{statement}\n"
        f"prefixes = {forbidden_prefixes!r}\n"
        "loaded = sorted(\n"
        "    m for m in sys.modules\n"
        "    if any(m == p or m.startswith(p + '.') for p in prefixes)\n"
        ")\n"
        "print(loaded)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", check],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"


@pytest.mark.parametrize(
    ("statement", "forbidden_prefixes"),
    [
        ("import tracecat.auth.saml", ("saml2",)),
        ("import tracecat.auth.mfa.webauthn", ("fido2",)),
        ("import tracecat.auth.mfa.service", ("fido2",)),
        ("import tracecat.ssh", ("paramiko",)),
        ("import tracecat.agent.resources.tools", ("fastmcp",)),
        ("import tracecat.workspace_sync.tags", ("github",)),
        (
            "import tracecat.workspace_sync.transport",
            ("github", "tracecat.vcs.github.app"),
        ),
        (
            "from tracecat.workflow.actions.schemas import ActionControlFlow\n"
            "ActionControlFlow(wait_until=None)",
            ("dateparser",),
        ),
    ],
    ids=[
        "saml",
        "mfa-webauthn",
        "mfa-service",
        "ssh",
        "agent-resource-tools",
        "workspace-sync-tags",
        "workspace-sync-transport",
        "workflow-action-schemas",
    ],
)
def test_importing_module_does_not_load_leaf_sdk(
    statement: str,
    forbidden_prefixes: tuple[str, ...],
) -> None:
    """Importing each touched module must not eagerly pull its leaf SDK."""
    _assert_not_loaded(statement, forbidden_prefixes)


def test_action_control_flow_wait_until_loads_dateparser_on_demand() -> None:
    """Setting wait_until validates through lazily imported dateparser in a clean process."""
    check = (
        "import sys\n"
        "from tracecat.workflow.actions.schemas import ActionControlFlow\n"
        "assert 'dateparser' not in sys.modules\n"
        "ActionControlFlow(wait_until=None)\n"
        "assert 'dateparser' not in sys.modules\n"
        "cf = ActionControlFlow(wait_until='2026-01-01T00:00:00Z')\n"
        "assert cf.wait_until == '2026-01-01T00:00:00Z'\n"
        "assert 'dateparser' in sys.modules\n"
        "try:\n"
        "    ActionControlFlow(wait_until='not-a-valid-date-xyz')\n"
        "except ValueError as exc:\n"
        "    assert 'wait_until' in str(exc)\n"
        "else:\n"
        "    raise AssertionError('Expected ValueError for invalid wait_until')\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", check],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "OK"
