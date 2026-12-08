"""The `<vendor>.base_url` workspace variable takes precedence over `base_url`.

Covers the Okta, Jira, Splunk, Elastic Security, Datadog, SentinelOne and
CrowdStrike templates, plus the Python actions they call.
"""

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from tracecat_registry import secrets
from tracecat_registry.integrations import crowdstrike_falconpy, splunk

from tracecat.expressions.eval import eval_templated_object

TEMPLATES = (
    Path(__file__).resolve().parents[2]
    / "packages"
    / "tracecat-registry"
    / "tracecat_registry"
    / "templates"
    / "tools"
)
# Template namespace directory -> workspace variable name.
VENDORS = {
    "okta": "okta",
    "jira": "jira",
    "splunk": "splunk",
    "elastic_security": "elastic_security",
    "datadog": "datadog",
    "sentinel_one": "sentinel_one",
    "crowdstrike": "crowdstrike",
}
# Splunk HEC uses its own endpoint (port 8088) and secret (`splunk_hec`), not the
# management API that `splunk.base_url` points at, so its input keeps precedence.
INPUT_FIRST = {Path("splunk/hec/submit_hec_event.yml")}
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
VARIABLE_URL = "https://configured.example.com"
INPUT_URL = "https://input.example.com"


def _strings(value: Any) -> Iterator[str]:
    match value:
        case str():
            yield value
        case dict():
            for item in value.values():
                yield from _strings(item)
        case list():
            for item in value:
                yield from _strings(item)
        case _:
            pass


def _vendor_templates() -> Iterator[tuple[str, Path]]:
    for directory, variable in VENDORS.items():
        for path in sorted((TEMPLATES / directory).rglob("*.yml")):
            yield variable, path


def _base_url_expressions(path: Path) -> list[tuple[str, str]]:
    """Return `(action, expression)` for each step expression reading `inputs.base_url`."""
    definition = yaml.safe_load(path.read_text())["definition"]
    found: list[tuple[str, str]] = []
    for step in definition.get("steps") or []:
        for text in _strings(step.get("args") or {}):
            for match in EXPRESSION.finditer(text):
                expression = match.group(1).strip()
                if "inputs.base_url" in expression:
                    found.append((step["action"], expression))
    return found


@pytest.mark.parametrize(
    ("variable", "path"),
    [
        pytest.param(variable, path, id=str(path.relative_to(TEMPLATES)))
        for variable, path in _vendor_templates()
    ],
)
def test_template_reads_workspace_variable_before_base_url(
    variable: str, path: Path
) -> None:
    definition = yaml.safe_load(path.read_text())["definition"]
    if "base_url" not in (definition.get("expects") or {}):
        pytest.skip("template has no base_url input")

    expressions = _base_url_expressions(path)
    assert expressions, "base_url input is declared but never used"
    for action, expression in expressions:
        if action == "tools.falconpy.call_command":
            # The Python action applies the same precedence itself.
            assert expression == "inputs.base_url"
        elif path.relative_to(TEMPLATES) in INPUT_FIRST:
            assert expression == f"inputs.base_url || VARS.{variable}.base_url"
        else:
            assert expression == f"VARS.{variable}.base_url || inputs.base_url"


def _host_expression(relative: str) -> str:
    definition = yaml.safe_load((TEMPLATES / relative).read_text())["definition"]
    for step in definition["steps"]:
        url = (step.get("args") or {}).get("url")
        if isinstance(url, str) and (match := EXPRESSION.match(url)):
            if "inputs.base_url" in match.group(1):
                return match.group(0)
    raise AssertionError(f"no step URL reads base_url in {relative}")


@pytest.mark.parametrize(
    ("relative", "variable"),
    [
        ("okta/get_user.yml", "okta"),
        ("jira/get_issue.yml", "jira"),
        ("splunk/search_events.yml", "splunk"),
        ("elastic_security/detections/search_detection_alerts.yml", "elastic_security"),
        ("datadog/list_security_signals.yml", "datadog"),
        ("sentinel_one/list_alerts.yml", "sentinel_one"),
    ],
)
@pytest.mark.parametrize(
    ("variables", "base_url", "expected"),
    [
        pytest.param(True, INPUT_URL, VARIABLE_URL, id="variable-and-input"),
        pytest.param(True, None, VARIABLE_URL, id="variable-only"),
        pytest.param(False, INPUT_URL, INPUT_URL, id="input-only"),
    ],
)
def test_template_host_resolution(
    relative: str,
    variable: str,
    variables: bool,
    base_url: str | None,
    expected: str,
) -> None:
    operand = {
        "inputs": {"base_url": base_url},
        "VARS": {variable: {"base_url": VARIABLE_URL}} if variables else {},
    }
    assert eval_templated_object(_host_expression(relative), operand=operand) == (
        expected
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "/web/api/v2.1/graphql",
        "web/api/v2.1/graphql",
        "@other.example.com/graphql",
        "//other.example.com/graphql",
    ],
)
def test_sentinel_one_graphql_endpoint_is_a_path(endpoint: str) -> None:
    path = TEMPLATES / "sentinel_one" / "graphql.yml"
    url = yaml.safe_load(path.read_text())["definition"]["steps"][0]["args"]["url"]
    operand = {
        "inputs": {"base_url": None, "endpoint": endpoint},
        "VARS": {"sentinel_one": {"base_url": VARIABLE_URL}},
    }
    resolved = eval_templated_object(url, operand=operand)
    assert resolved.startswith(f"{VARIABLE_URL}/")
    assert "//" not in resolved.removeprefix("https://")


RUN_ENVIRONMENT = "production"


class _FakeVariables:
    """Variable values keyed by `(environment, name, key)`."""

    def __init__(self, values: dict[tuple[str, str, str], str]) -> None:
        self.values = values

    async def get_or_default(
        self, name: str, key: str, default: str | None, *, environment: str
    ) -> str | None:
        return self.values.get((environment, name, key), default)


class _FakeVariablesClient:
    def __init__(self, values: dict[tuple[str, str, str], str]) -> None:
        self.aio = _FakeVariables(values)


class _FakeContext:
    def __init__(self, values: dict[tuple[str, str, str], str]) -> None:
        self.environment = RUN_ENVIRONMENT
        self.variables = _FakeVariablesClient(values)


class _Stop(Exception):
    pass


@contextlib.contextmanager
def registry_secrets() -> Iterator[None]:
    # Set inside the async test: a sync fixture's context doesn't reach it.
    token = secrets.set_context(
        {
            "CROWDSTRIKE_CLIENT_ID": "id",
            "CROWDSTRIKE_CLIENT_SECRET": "secret",
            "SPLUNK_API_KEY": "key",
        }
    )
    try:
        yield
    finally:
        secrets.reset_context(token)


PRECEDENCE_CASES = [
    pytest.param(RUN_ENVIRONMENT, INPUT_URL, VARIABLE_URL, id="variable-and-input"),
    pytest.param(RUN_ENVIRONMENT, None, VARIABLE_URL, id="variable-only"),
    pytest.param(None, INPUT_URL, INPUT_URL, id="input-only"),
    pytest.param("staging", INPUT_URL, INPUT_URL, id="variable-in-other-environment"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("variable_environment", "base_url", "expected"), PRECEDENCE_CASES
)
async def test_falconpy_base_url_precedence(
    monkeypatch: pytest.MonkeyPatch,
    variable_environment: str | None,
    base_url: str | None,
    expected: str,
) -> None:
    values = (
        {(variable_environment, "crowdstrike", "base_url"): VARIABLE_URL}
        if variable_environment
        else {}
    )
    monkeypatch.setattr(crowdstrike_falconpy, "ctx", _FakeContext(values))
    seen: list[str | None] = []

    class FakeHarness:
        def __init__(self, *, base_url: str | None, **_: Any) -> None:
            seen.append(base_url)
            raise _Stop

    monkeypatch.setattr(crowdstrike_falconpy, "APIHarnessV2", FakeHarness)

    with registry_secrets(), pytest.raises(_Stop):
        await crowdstrike_falconpy.call_command(
            operation_id="GetDeviceDetailsV2", base_url=base_url
        )
    assert seen == [expected]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("variable_environment", "base_url", "expected"), PRECEDENCE_CASES
)
async def test_splunk_kv_upload_base_url_precedence(
    monkeypatch: pytest.MonkeyPatch,
    variable_environment: str | None,
    base_url: str | None,
    expected: str,
) -> None:
    values = (
        {(variable_environment, "splunk", "base_url"): VARIABLE_URL}
        if variable_environment
        else {}
    )
    monkeypatch.setattr(splunk, "ctx", _FakeContext(values))
    seen: list[str] = []

    async def fake_download(url: str, *, headers: Any, verify_ssl: bool) -> str:
        return "name\nvalue\n"

    async def fake_exists(client: Any, **_: Any) -> bool:
        seen.append(str(client.base_url).rstrip("/"))
        raise _Stop

    monkeypatch.setattr(splunk, "_download_csv", fake_download)
    monkeypatch.setattr(splunk, "_collection_exists", fake_exists)

    with registry_secrets(), pytest.raises(_Stop):
        await splunk.upload_csv_to_kv_collection(
            csv_url="https://files.example.com/data.csv",
            collection="lookup",
            base_url=base_url,
        )
    assert seen == [expected]
