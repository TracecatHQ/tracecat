from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import pytest

import tracecat.config as tracecat_config
from tracecat.config import bound_env, env_bool, env_networks, env_ports
from tracecat.feature_flags.enums import FeatureFlag

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = REPO_ROOT / "tracecat" / "config.py"
SANDBOX_POLICY_COMPOSE_ENV_FILES = (
    REPO_ROOT / "docker-compose.yml",
    REPO_ROOT / "docker-compose.dev.yml",
    REPO_ROOT / "docker-compose.local.yml",
)
# The sandbox and lite Compose files are overrides and inherit policy variables from a base.
COMPOSE_ENV_FILES = (
    *SANDBOX_POLICY_COMPOSE_ENV_FILES,
    REPO_ROOT / "docker-compose.sandbox.yml",
    REPO_ROOT / "docker-compose.lite.yml",
)
ENV_EXAMPLE_FILES = (REPO_ROOT / ".env.example",)
DEPLOYMENT_ENV_FILES = (*COMPOSE_ENV_FILES, *ENV_EXAMPLE_FILES)
TRACED_COMPOSE_ENV_FILES = SANDBOX_POLICY_COMPOSE_ENV_FILES
TRACED_COMPOSE_SERVICES = (
    "api",
    "worker",
    "executor",
    "agent-worker",
    "agent-executor",
)
PLATFORM_OTEL_COMPOSE_ENV = (
    "TRACECAT__PLATFORM_OTEL_ENABLED: ${TRACECAT__PLATFORM_OTEL_ENABLED:-false}",
    "OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_EXPORTER_OTLP_ENDPOINT:-http://localhost:4318}",
    "OTEL_TRACES_SAMPLER: ${OTEL_TRACES_SAMPLER:-parentbased_traceidratio}",
    "OTEL_TRACES_SAMPLER_ARG: ${OTEL_TRACES_SAMPLER_ARG:-1.0}",
)
PLATFORM_OTEL_HEADERS_COMPOSE_ENV = (
    "OTEL_EXPORTER_OTLP_HEADERS: ${OTEL_EXPORTER_OTLP_HEADERS:-}"
)
SANDBOX_POLICY_ENV_VARS = {
    "TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_INSTALL_ALLOWED_EGRESS_TCP_PORTS",
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_TCP_PORTS",
    "TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_SCRIPT_ALLOWED_EGRESS_TCP_PORTS",
    "TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_ACTION_ALLOWED_EGRESS_TCP_PORTS",
    "TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_AGENT_ALLOWED_EGRESS_TCP_PORTS",
    "TRACECAT__SANDBOX_BLOCKED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_DNS_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_ALLOW_PUBLIC_IPV6_EGRESS",
}
REGISTRY_POLICY_ENV_VARS = {
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_CIDRS",
    "TRACECAT__SANDBOX_REGISTRY_ALLOWED_EGRESS_TCP_PORTS",
}
SENTRY_PLATFORM_COMPOSE_SERVICES = (
    "api",
    "worker",
    "agent-worker",
    "executor",
    "agent-executor",
)
SMTP_COMPOSE_ENV = (
    "TRACECAT__SMTP_HOST: ${TRACECAT__SMTP_HOST:-}",
    "TRACECAT__SMTP_PORT: ${TRACECAT__SMTP_PORT:-587}",
    "TRACECAT__SMTP_USER: ${TRACECAT__SMTP_USER:-}",
    "TRACECAT__SMTP_PASSWORD: ${TRACECAT__SMTP_PASSWORD:-}",
    "TRACECAT__EMAIL_FROM: ${TRACECAT__EMAIL_FROM:-}",
)


def _config_bool_env_vars() -> set[str]:
    tree = ast.parse(CONFIG_PATH.read_text())
    env_vars: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "env_bool"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            env_vars.add(node.args[0].value)
    return env_vars


def test_bound_env_returns_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_BOUND_ENV", raising=False)

    result = bound_env("TEST_BOUND_ENV", 16, lower=8)

    assert result == 16


@pytest.mark.parametrize("default", [False, True])
def test_env_bool_returns_default_when_unset(
    monkeypatch: pytest.MonkeyPatch, default: bool
) -> None:
    monkeypatch.delenv("TEST_BOOL_ENV", raising=False)

    result = env_bool("TEST_BOOL_ENV", default=default)

    assert result is default


@pytest.mark.parametrize("raw_value", ["", "   "])
@pytest.mark.parametrize("default", [False, True])
def test_env_bool_returns_default_for_blank_values(
    monkeypatch: pytest.MonkeyPatch, raw_value: str, default: bool
) -> None:
    monkeypatch.setenv("TEST_BOOL_ENV", raw_value)

    result = env_bool("TEST_BOOL_ENV", default=default)

    assert result is default


@pytest.mark.parametrize("raw_value", ["1", "true", "TRUE", "yes", "on"])
def test_env_bool_parses_true_tokens(
    monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    monkeypatch.setenv("TEST_BOOL_ENV", raw_value)

    result = env_bool("TEST_BOOL_ENV", default=False)

    assert result is True


@pytest.mark.parametrize("raw_value", ["0", "false", "FALSE", "no", "off"])
def test_env_bool_parses_false_tokens(
    monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    monkeypatch.setenv("TEST_BOOL_ENV", raw_value)

    result = env_bool("TEST_BOOL_ENV", default=True)

    assert result is False


def test_env_bool_rejects_invalid_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOOL_ENV", "not-a-bool")

    with pytest.raises(ValueError, match="TEST_BOOL_ENV must be a boolean"):
        env_bool("TEST_BOOL_ENV", default=True)


def test_env_networks_parses_ipv4_and_ipv6_cidrs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "TEST_NETWORKS_ENV",
        "10.42.0.0/16, 203.0.113.10, 2001:db8::/48",
    )

    networks = env_networks("TEST_NETWORKS_ENV")

    assert tuple(str(network) for network in networks) == (
        "10.42.0.0/16",
        "203.0.113.10/32",
        "2001:db8::/48",
    )


def test_env_networks_rejects_invalid_cidr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_NETWORKS_ENV", "10.42.0.0/16,not-a-cidr")

    with pytest.raises(ValueError, match="TEST_NETWORKS_ENV contains an invalid CIDR"):
        env_networks("TEST_NETWORKS_ENV")


def test_env_ports_parses_and_deduplicates_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_PORTS_ENV", "443, 8443,443")

    assert env_ports("TEST_PORTS_ENV", default=(80,)) == (443, 8443)


@pytest.mark.parametrize("raw_value", ["not-a-port", "0", "65536"])
def test_env_ports_rejects_invalid_ports(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str,
) -> None:
    monkeypatch.setenv("TEST_PORTS_ENV", raw_value)

    with pytest.raises(ValueError, match="TEST_PORTS_ENV contains an invalid port"):
        env_ports("TEST_PORTS_ENV", default=(443,))


@pytest.mark.parametrize("raw_value", [None, "", "   "])
def test_env_ports_uses_default_when_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str | None,
) -> None:
    if raw_value is None:
        monkeypatch.delenv("TEST_PORTS_ENV", raising=False)
    else:
        monkeypatch.setenv("TEST_PORTS_ENV", raw_value)

    assert env_ports("TEST_PORTS_ENV", default=(80, 443)) == (80, 443)


@pytest.mark.parametrize("raw_value", [None, "", "  "])
def test_env_networks_uses_default_when_unset_or_blank(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str | None,
) -> None:
    if raw_value is None:
        monkeypatch.delenv("TEST_NETWORKS_ENV", raising=False)
    else:
        monkeypatch.setenv("TEST_NETWORKS_ENV", raw_value)
    default = env_networks(
        "TEST_NETWORKS_ENV", default=tracecat_config.TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS
    )

    assert default == tracecat_config.TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS


def test_audit_trusted_proxy_env_is_wired_to_deployments() -> None:
    """Both audit consumers (api, mcp) must receive the override in every target."""
    name = "TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS"
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        source = path.read_text()
        for service in ("api", "mcp"):
            match = re.search(
                rf"(?ms)^  {service}:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
                source,
            )
            assert match is not None, f"{path.name}: no {service} service block"
            assert name in match.group("body"), f"{path.name}: {service}"
    fargate = REPO_ROOT / "deployments/fargate"
    assert name in (fargate / "modules/ecs/locals.tf").read_text()
    for tf in ("variables.tf", "main.tf", "modules/ecs/variables.tf"):
        assert "audit_trusted_proxy_cidrs" in (fargate / tf).read_text(), tf


def test_outbound_private_cidrs_are_wired_to_deployments() -> None:
    """Validation, gateway, agent, and search-indexing processes share the policy."""
    name = "TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS"
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        for service in (
            "api",
            "litellm",
            "agent-executor",
            "agent-worker",
            "background-worker",
        ):
            match = re.search(
                rf"(?ms)^  {service}:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
                path.read_text(),
            )
            assert match is not None, f"{path.name}: no {service} service block"
            assert f"{name}: ${{{name}:-}}" in match.group("body"), (
                f"{path.name}: {service} must forward the override and default to empty"
            )
    fargate = REPO_ROOT / "deployments/fargate"
    assert (
        f"{name} = var.outbound_allowed_private_cidrs"
        in (fargate / "modules/ecs/locals.tf").read_text()
    )
    assert re.search(
        r"outbound_allowed_private_cidrs\s*=\s*var.outbound_allowed_private_cidrs",
        (fargate / "main.tf").read_text(),
    )
    for tf in ("variables.tf", "modules/ecs/variables.tf"):
        assert re.search(
            r'variable "outbound_allowed_private_cidrs" \{[^}]*default\s*=\s*""',
            (fargate / tf).read_text(),
        ), tf


def test_slack_ingress_mode_is_wired_to_the_fargate_api_only() -> None:
    """An Enterprise deployment setting: Fargate's API task only, never Compose."""
    name = "TRACECAT__SLACK_INGRESS_MODE"
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        assert name not in path.read_text(), path.name
    assert name not in (REPO_ROOT / ".env.example").read_text()

    fargate = REPO_ROOT / "deployments/fargate"
    locals_tf = (fargate / "modules/ecs/locals.tf").read_text()
    api_env = re.search(r"(?ms)^  api_env = \[\n(?P<body>.*?)^  \]\n", locals_tf)
    assert api_env is not None
    assert re.search(rf"{name}\s*=\s*var\.slack_ingress_mode", api_env.group("body"))
    assert name not in locals_tf.replace(api_env.group(0), ""), "api_env only"
    assert re.search(
        r"slack_ingress_mode\s*=\s*var.slack_ingress_mode",
        (fargate / "main.tf").read_text(),
    )
    for tf in ("variables.tf", "modules/ecs/variables.tf"):
        block = re.search(
            r'(?ms)^variable "slack_ingress_mode" \{\n(?P<body>.*?)^\}',
            (fargate / tf).read_text(),
        )
        assert block is not None, tf
        assert re.search(r'default\s*=\s*"http"', block.group("body")), tf
        # Accepted values live in the enterprise docs, not this repo.
        assert "validation" not in block.group("body"), tf


def test_smtp_env_is_wired_to_api_deployments() -> None:
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        source = path.read_text().replace(" # Sensitive", "")
        api_match = re.search(
            r"(?ms)^  api:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        assert api_match is not None
        for env_line in SMTP_COMPOSE_ENV:
            assert env_line in api_match.group("body"), f"{path.name}: {env_line}"

    fargate = REPO_ROOT / "deployments/fargate"
    for name in (
        "smtp_host",
        "smtp_port",
        "smtp_user",
        "smtp_password",
        "email_from",
    ):
        assert (
            name in (fargate / "modules/ecs/locals.tf").read_text()
            or name in (fargate / "modules/ecs/secrets.tf").read_text()
        )
    for tf in ("variables.tf", "main.tf", "modules/ecs/variables.tf"):
        source = (fargate / tf).read_text()
        for name in (
            "smtp_password_arn",
            "smtp_host",
            "smtp_port",
            "smtp_user",
            "email_from",
        ):
            assert name in source, f"{tf}: {name}"


def test_workload_identity_keyring_is_wired_only_to_api_deployments() -> None:
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        source = path.read_text()
        matches = re.findall(
            r"(?ms)^  ([a-z][a-z0-9_-]*):\n(.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        services_with_keyring = [
            svc
            for svc, body in matches
            if "TRACECAT__WORKLOAD_IDENTITY_KEYRING" in body
        ]
        assert services_with_keyring == ["api"], f"{path.name}: {services_with_keyring}"

    fargate = REPO_ROOT / "deployments/fargate"
    for rel in ("variables.tf", "main.tf", "modules/ecs/variables.tf"):
        assert "workload_identity_keyring_arn" in (fargate / rel).read_text(), rel

    secrets_tf = (fargate / "modules/ecs/secrets.tf").read_text()
    assert re.search(r'name\s*=\s*"TRACECAT__WORKLOAD_IDENTITY_KEYRING"', secrets_tf)
    assert "local.workload_identity_keyring_secret" in secrets_tf
    for forbidden in (
        "required_tracecat_base_secrets",
        "worker_secrets",
        "agent_worker_secrets",
        "executor_secrets",
        "litellm_secrets",
        "mcp_secrets",
    ):
        block = re.search(rf"{forbidden}\s*=.*?(?=\n\n|\Z)", secrets_tf, re.S)
        assert block is not None and "workload_identity_keyring" not in block.group(0)

    iam_tf = (fargate / "modules/ecs/iam.tf").read_text()
    assert "workload_identity_keyring_access" in iam_tf
    assert "api_execution_workload_identity_keyring" in iam_tf


def test_sandbox_policy_env_vars_are_wired_to_compose_files() -> None:
    missing_by_file = {
        str(path.relative_to(REPO_ROOT)): sorted(
            name for name in SANDBOX_POLICY_ENV_VARS if name not in path.read_text()
        )
        for path in SANDBOX_POLICY_COMPOSE_ENV_FILES
    }
    missing_by_file = {
        path: missing for path, missing in missing_by_file.items() if missing
    }

    assert not missing_by_file


def test_registry_policy_env_vars_are_regular_executor_only() -> None:
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        source = path.read_text()
        executor_match = re.search(
            r"(?ms)^  executor:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        agent_executor_match = re.search(
            r"(?ms)^  agent-executor:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        assert executor_match is not None
        assert agent_executor_match is not None

        executor_source = executor_match.group("body")
        agent_executor_source = agent_executor_match.group("body")
        for name in REGISTRY_POLICY_ENV_VARS:
            assert name in executor_source
            assert name not in agent_executor_source


def test_config_boolean_env_values_use_env_bool() -> None:
    source = CONFIG_PATH.read_text()
    forbidden_patterns = {
        r"\.lower\(\)\s*==\s*['\"]true['\"]": "inline true comparison",
        r"\.lower\(\)\s+in\s+\(": "inline truthy token tuple",
        r"bool\(\s*(?:os\.environ\.get|os\.getenv)\(": "bool(os.environ.get(...))",
    }

    violations = [
        f"{description}: {pattern}"
        for pattern, description in forbidden_patterns.items()
        if re.search(pattern, source)
    ]

    assert not violations, (
        "Boolean environment variables in tracecat/config.py must use env_bool(): "
        + ", ".join(violations)
    )


def test_boolean_env_values_preserve_defaults_and_compose_overrides() -> None:
    bool_env_vars = _config_bool_env_vars()
    assert bool_env_vars

    violations: list[str] = []
    for path in DEPLOYMENT_ENV_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for env_var in bool_env_vars:
                if re.fullmatch(rf"{re.escape(env_var)}=", stripped):
                    violations.append(
                        f"{path.relative_to(REPO_ROOT)}:{lineno}: {stripped}"
                    )
                if re.fullmatch(
                    rf"{re.escape(env_var)}:\s*\$\{{{re.escape(env_var)}\}}",
                    stripped,
                ):
                    violations.append(
                        f"{path.relative_to(REPO_ROOT)}:{lineno}: {stripped}"
                    )
                if re.fullmatch(
                    rf"-\s*{re.escape(env_var)}=\$\{{{re.escape(env_var)}\}}",
                    stripped,
                ):
                    violations.append(
                        f"{path.relative_to(REPO_ROOT)}:{lineno}: {stripped}"
                    )
                if path in COMPOSE_ENV_FILES and (
                    re.fullmatch(
                        rf"{re.escape(env_var)}:\s*['\"]?(?:true|false)['\"]?",
                        stripped,
                        flags=re.IGNORECASE,
                    )
                    or re.fullmatch(
                        rf"-\s*{re.escape(env_var)}=['\"]?(?:true|false)['\"]?",
                        stripped,
                        flags=re.IGNORECASE,
                    )
                ):
                    violations.append(
                        f"{path.relative_to(REPO_ROOT)}:{lineno}: {stripped}"
                    )

    assert not violations, (
        "Boolean env vars must not be blank/defaultless. Compose files must use "
        "`${VAR:-default}` instead of hardcoded literals so .env overrides still "
        "work: " + ", ".join(violations)
    )


@pytest.mark.parametrize("path", TRACED_COMPOSE_ENV_FILES, ids=lambda path: path.name)
@pytest.mark.parametrize("service", TRACED_COMPOSE_SERVICES)
def test_platform_otel_env_is_forwarded_to_traced_compose_services(
    path: Path, service: str
) -> None:
    source = path.read_text()
    service_match = re.search(
        rf"^  {re.escape(service)}:\n(?P<body>.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)",
        source,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert service_match is not None

    service_body = service_match.group("body")
    for env_line in PLATFORM_OTEL_COMPOSE_ENV:
        assert env_line in service_body
    if service in {"executor", "agent-executor"}:
        assert PLATFORM_OTEL_HEADERS_COMPOSE_ENV not in service_body
    else:
        assert PLATFORM_OTEL_HEADERS_COMPOSE_ENV in service_body


@pytest.mark.parametrize("path", TRACED_COMPOSE_ENV_FILES, ids=lambda path: path.name)
@pytest.mark.parametrize("service", SENTRY_PLATFORM_COMPOSE_SERVICES)
def test_sentry_dsn_is_forwarded_to_platform_compose_services(
    path: Path, service: str
) -> None:
    source = path.read_text()
    service_match = re.search(
        rf"^  {re.escape(service)}:\n(?P<body>.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)",
        source,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert service_match is not None

    assert "SENTRY_DSN: ${SENTRY_DSN:-}" in service_match.group("body")


def test_bound_env_clamps_below_lower(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOUND_ENV", "4")

    result = bound_env("TEST_BOUND_ENV", 16, lower=8)

    assert result == 8


def test_bound_env_clamps_above_upper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOUND_ENV", "99")

    result = bound_env("TEST_BOUND_ENV", 16, upper=32)

    assert result == 32


def test_bound_env_parses_float(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BOUND_ENV", "1.5")

    result = bound_env("TEST_BOUND_ENV", 0.5, lower=0.0, upper=2.0)

    assert result == 1.5


def test_bound_env_uses_default_for_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_BOUND_ENV", "")

    result = bound_env("TEST_BOUND_ENV", 10, lower=8)

    assert result == 10


def test_removed_agent_runtime_feature_flag_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deployments that still set the removed flag keep starting."""
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__FEATURE_FLAGS", "agent-runtime,ai-ranking")
            reloaded_config = importlib.reload(tracecat_config)
            assert reloaded_config.TRACECAT__FEATURE_FLAGS == {FeatureFlag.AI_RANKING}
    finally:
        importlib.reload(tracecat_config)


def test_action_gateway_socket_uses_default_for_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__ACTION_GATEWAY_SOCKET", "")

            reloaded_config = importlib.reload(tracecat_config)

            assert (
                reloaded_config.TRACECAT__ACTION_GATEWAY_SOCKET
                == "/var/run/tracecat/action-gateway.sock"
            )
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize("port", ["0", "65536", "-1"])
def test_smtp_port_rejects_out_of_range(
    monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__SMTP_PORT", port)

            with pytest.raises(ValueError, match="TRACECAT__SMTP_PORT"):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


def test_smtp_password_preserves_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__SMTP_PASSWORD", " secret ")

            reloaded_config = importlib.reload(tracecat_config)

            assert reloaded_config.TRACECAT__SMTP_PASSWORD == " secret "

        with monkeypatch.context() as env:
            env.setenv("TRACECAT__SMTP_PASSWORD", "   ")

            reloaded_config = importlib.reload(tracecat_config)

            assert reloaded_config.TRACECAT__SMTP_PASSWORD is None
    finally:
        importlib.reload(tracecat_config)


def test_content_pack_dir_defaults_to_the_source_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__CONTENT_PACK_DIR", "")

            reloaded_config = importlib.reload(tracecat_config)

            content_pack_dir = Path(reloaded_config.TRACECAT__CONTENT_PACK_DIR)
            assert content_pack_dir.resolve() == repo_root / "content" / "builtin"
    finally:
        importlib.reload(tracecat_config)


def test_copilot_skills_dir_uses_default_for_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__COPILOT_SKILLS_DIR", "")

            reloaded_config = importlib.reload(tracecat_config)

            assert (
                reloaded_config.TRACECAT__COPILOT_SKILLS_DIR
                == "/var/lib/tracecat/copilot-skills"
            )
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    ("sandbox_timeout", "expected_drain_timeout"),
    [(None, 10860), (900, 960), (7200, 7260)],
)
def test_agent_executor_drain_default_covers_all_supported_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_timeout: int | None,
    expected_drain_timeout: int,
) -> None:
    try:
        with monkeypatch.context() as env:
            if sandbox_timeout is None:
                env.delenv("TRACECAT__AGENT_SANDBOX_TIMEOUT", raising=False)
            else:
                env.setenv("TRACECAT__AGENT_SANDBOX_TIMEOUT", str(sandbox_timeout))
            env.delenv(
                "TRACECAT__AGENT_EXECUTOR_GRACEFUL_SHUTDOWN_TIMEOUT",
                raising=False,
            )

            reloaded_config = importlib.reload(tracecat_config)

            assert reloaded_config.TRACECAT__AGENT_SANDBOX_TIMEOUT == (
                expected_drain_timeout - 60
            )
            assert (
                reloaded_config.TRACECAT__AGENT_EXECUTOR_GRACEFUL_SHUTDOWN_TIMEOUT
                == expected_drain_timeout
            )
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        pytest.param(
            {},
            (100, 1000, 30_000),
            id="defaults",
        ),
        pytest.param(
            {
                "TRACECAT__LIMIT_AGG_GROUPS_DEFAULT": "250",
                "TRACECAT__LIMIT_AGG_GROUPS_MAX": "2000",
                "TRACECAT__AGG_STATEMENT_TIMEOUT_MS": "15000",
            },
            (250, 2000, 15_000),
            id="operator-overrides",
        ),
        pytest.param(
            {
                "TRACECAT__AGG_STATEMENT_TIMEOUT_MS": "2147483648",
            },
            (100, 1000, 2_147_483_647),
            id="timeout-clamped-to-postgres-maximum",
        ),
    ],
)
def test_aggregation_query_config(
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, str],
    expected: tuple[int, int, int],
) -> None:
    names = (
        "TRACECAT__LIMIT_AGG_GROUPS_DEFAULT",
        "TRACECAT__LIMIT_AGG_GROUPS_MAX",
        "TRACECAT__AGG_STATEMENT_TIMEOUT_MS",
    )
    try:
        with monkeypatch.context() as env:
            for name in names:
                env.delenv(name, raising=False)
            for name, value in values.items():
                env.setenv(name, value)

            reloaded_config = importlib.reload(tracecat_config)

            assert (
                reloaded_config.TRACECAT__LIMIT_AGG_GROUPS_DEFAULT,
                reloaded_config.TRACECAT__LIMIT_AGG_GROUPS_MAX,
                reloaded_config.TRACECAT__AGG_STATEMENT_TIMEOUT_MS,
            ) == expected
    finally:
        importlib.reload(tracecat_config)


def test_executor_concurrency_uses_bounded_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    try:
        with monkeypatch.context() as env:
            env.delenv("TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES", raising=False)
            env.delenv("TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS", raising=False)

            reloaded_config = importlib.reload(tracecat_config)

            assert reloaded_config.TRACECAT__EXECUTOR_MAX_CONCURRENT_ACTIVITIES == 16
            assert reloaded_config.TRACECAT__EXECUTOR_THREADPOOL_MAX_WORKERS == 16
    finally:
        importlib.reload(tracecat_config)


def test_bound_env_rejects_invalid_numeric_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_BOUND_ENV", "not-a-number")

    with pytest.raises(ValueError, match="TEST_BOUND_ENV must be an integer"):
        bound_env("TEST_BOUND_ENV", 16, lower=8)


def test_bound_env_rejects_invalid_bounds() -> None:
    with pytest.raises(
        ValueError, match="lower \\(10\\) cannot be greater than upper \\(8\\)"
    ):
        bound_env("TEST_BOUND_ENV", 16, lower=10, upper=8)


def test_platform_otel_operator_settings_are_not_advertised_in_env_example() -> None:
    source = (REPO_ROOT / ".env.example").read_text()
    assert "TRACECAT__PLATFORM_OTEL_ENABLED" not in source
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in source
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in source


@pytest.mark.parametrize(
    "raw,expected", [("", None), ("  \t", None), ("8192", 8192), (" 8192 ", 8192)]
)
def test_sandbox_address_space_override(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: int | None
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__SANDBOX_ADDRESS_SPACE_MB", raw)
            reloaded_config = importlib.reload(tracecat_config)
            assert reloaded_config.TRACECAT__SANDBOX_ADDRESS_SPACE_MB == expected
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    "name",
    ["TRACECAT__SANDBOX_DEFAULT_MEMORY_MB", "TRACECAT__SANDBOX_ADDRESS_SPACE_MB"],
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_sandbox_memory_limits_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv(name, value)
            with pytest.raises(ValueError, match=name):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize("value", ["0", "-1", "1.5"])
def test_background_activity_capacity_rejects_invalid_values(monkeypatch, value):
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__BACKGROUND_MAX_CONCURRENT_ACTIVITIES", value)
            with pytest.raises(ValueError):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize("path", SANDBOX_POLICY_COMPOSE_ENV_FILES, ids=lambda p: p.name)
@pytest.mark.parametrize(
    "setting",
    [
        "TRACECAT__AGENT_SANDBOX_TIMEOUT",
        "TRACECAT__CONTEXT_COMPRESSION_ENABLED",
        "TRACECAT__CONTEXT_COMPRESSION_THRESHOLD_KB",
    ],
)
def test_background_worker_shared_settings_match_other_services(
    path: Path, setting: str
) -> None:
    """Background activities use the same validation and payload codec settings."""
    source = path.read_text()
    values = []
    for service in ("api", "worker", "background-worker", "executor", "agent-executor"):
        block = re.search(
            rf"(?ms)^  {service}:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        assert block is not None
        value = re.search(rf"{setting}:\s*(\S+)", block["body"])
        assert value is not None, service
        values.append(value[1])
    assert len(set(values)) == 1, values


def test_managed_sns_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    names = (
        "TRACECAT__MANAGED_SNS_ENABLED",
        "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS",
        "TRACECAT__MANAGED_SNS_TOPIC_PREFIX",
        "TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE",
    )
    try:
        with monkeypatch.context() as env:
            for name in names:
                env.delenv(name, raising=False)
            reloaded = importlib.reload(tracecat_config)
            assert reloaded.TRACECAT__MANAGED_SNS_ENABLED is False
            assert reloaded.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS == ()
            assert reloaded.TRACECAT__MANAGED_SNS_TOPIC_PREFIX == "tracecat-ingest-"
            assert reloaded.TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE == 25

        with monkeypatch.context() as env:
            for name in names:
                env.setenv(name, "   ")
            reloaded = importlib.reload(tracecat_config)
            assert reloaded.TRACECAT__MANAGED_SNS_ENABLED is False
            assert reloaded.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS == ()
            assert reloaded.TRACECAT__MANAGED_SNS_TOPIC_PREFIX == "tracecat-ingest-"
            assert reloaded.TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE == 25
    finally:
        importlib.reload(tracecat_config)


def test_managed_sns_config_parses_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__MANAGED_SNS_ENABLED", "true")
            env.setenv(
                "TRACECAT__MANAGED_SNS_ALLOWED_REGIONS",
                " US-EAST-1 , eu-west-1, us-east-1, ",
            )
            env.setenv("TRACECAT__MANAGED_SNS_TOPIC_PREFIX", " custom_ingest-1 ")
            env.setenv("TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", " 50 ")

            reloaded = importlib.reload(tracecat_config)

            assert reloaded.TRACECAT__MANAGED_SNS_ENABLED is True
            assert reloaded.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS == (
                "us-east-1",
                "eu-west-1",
            )
            assert reloaded.TRACECAT__MANAGED_SNS_TOPIC_PREFIX == "custom_ingest-1"
            assert reloaded.TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE == 50
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    "raw_regions",
    ["*", "us-east", "us_east_1", "us-east-1,invalid", "us-east-1:*"],
)
def test_managed_sns_allowed_regions_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, raw_regions: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__MANAGED_SNS_ALLOWED_REGIONS", raw_regions)
            with pytest.raises(
                ValueError, match="TRACECAT__MANAGED_SNS_ALLOWED_REGIONS"
            ):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize(
    "raw_prefix",
    [
        "a",
        "short",
        "*",
        "tracecat-*",
        "tracecat:ingest",
        "-leading",
        "prefix.fifo",
        "a" * 65,
    ],
)
def test_managed_sns_topic_prefix_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, raw_prefix: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__MANAGED_SNS_TOPIC_PREFIX", raw_prefix)
            with pytest.raises(ValueError, match="TRACECAT__MANAGED_SNS_TOPIC_PREFIX"):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


@pytest.mark.parametrize("raw_cap", ["0", "-1", "not-an-int", "1.5"])
def test_managed_sns_max_sources_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, raw_cap: str
) -> None:
    try:
        with monkeypatch.context() as env:
            env.setenv("TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE", raw_cap)
            with pytest.raises(ValueError):
                importlib.reload(tracecat_config)
    finally:
        importlib.reload(tracecat_config)


def test_ui_does_not_receive_service_key_in_deployments() -> None:
    """The UI must not receive TRACECAT__SERVICE_KEY in Compose, and Fargate forwards the legacy flag."""
    for path in SANDBOX_POLICY_COMPOSE_ENV_FILES:
        match = re.search(
            r"(?ms)^  ui:\n(?P<body>.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            path.read_text(),
        )
        assert match is not None, f"{path.name}: no ui service block"
        assert "TRACECAT__SERVICE_KEY" not in match.group("body"), (
            f"{path.name}: ui must not receive TRACECAT__SERVICE_KEY"
        )

    # Rendered Fargate ECS task definitions and IAM grants are tested in
    # deployments/fargate/modules/ecs/tests/ui_service_key.tftest.hcl.
    # Here we verify the root module forwards the toggle to the ecs submodule.
    fargate = REPO_ROOT / "deployments/fargate"
    assert re.search(
        r"ui_legacy_service_key_enabled\s*=\s*var\.ui_legacy_service_key_enabled",
        (fargate / "main.tf").read_text(),
    )
    assert re.search(
        r'variable "ui_legacy_service_key_enabled" \{[^}]*default\s*=\s*true',
        (fargate / "variables.tf").read_text(),
    )
