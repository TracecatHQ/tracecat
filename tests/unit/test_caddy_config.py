from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_compose_caddy_canonicalizes_mcp_oauth_client_ip() -> None:
    caddyfile = (REPO_ROOT / "Caddyfile").read_text()
    oauth_routes = caddyfile.split("@mcp_oauth_routes", maxsplit=1)[1].split(
        "reverse_proxy http://ui:3000", maxsplit=1
    )[0]

    for path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/authorize",
        "/token",
        "/register",
        "/consent",
        "/auth/callback",
    ):
        assert path in oauth_routes
    assert "trusted_proxies_strict" in caddyfile
    assert "header_up X-Forwarded-For {client_ip}" in oauth_routes
    assert "header_up X-Real-IP {client_ip}" in oauth_routes


def _upstream_block(config: str, upstream: str) -> str:
    """Return the header_up lines of a Caddyfile reverse_proxy block."""
    after = config.split(upstream, maxsplit=1)[1]
    lines = []
    for line in after.splitlines()[1:]:
        if line.strip() == "}":
            break
        lines.append(line.strip())
    return "\n".join(lines)


def test_api_upstream_forwards_host_and_proto_for_oidc_discovery() -> None:
    """The MCP OIDC discovery endpoint builds advertised endpoint URLs from
    X-Forwarded-Host/Proto, so the api upstream must forward both."""
    caddyfile = (REPO_ROOT / "Caddyfile").read_text()
    api_upstream = _upstream_block(caddyfile, "reverse_proxy http://api:8000")
    assert "header_up X-Forwarded-Host {host}" in api_upstream
    assert "header_up X-Forwarded-Proto {scheme}" in api_upstream

    fargate_config = (
        REPO_ROOT / "deployments/fargate/modules/ecs/ecs-caddy.tf"
    ).read_text()
    fargate_api_upstream = _upstream_block(
        fargate_config, "reverse_proxy http://api-service:8000"
    )
    assert "header_up X-Forwarded-Host {host}" in fargate_api_upstream
    assert "header_up X-Forwarded-Proto {scheme}" in fargate_api_upstream


def test_fargate_alb_traffic_bypasses_service_connect_proxy() -> None:
    """The ALB must be Caddy's direct peer so its X-Forwarded-For is trusted."""
    caddy_config = (
        REPO_ROOT / "deployments/fargate/modules/ecs/ecs-caddy.tf"
    ).read_text()

    assert "ingress_port_override = 15080" in caddy_config
    assert "containerPort = 80" in caddy_config
    assert (
        'trusted_proxies static ${join(" ", var.public_subnet_cidrs)}\n' in caddy_config
    )
    assert "trusted_proxies_strict" in caddy_config
    assert "127.0.0.1/32" not in caddy_config


def test_api_internal_routes_are_not_exposed_through_caddy() -> None:
    """Service-key routes such as workload identity must stay off the public edge."""
    block = "@internal path /internal /internal/*\n"
    for path, upstream in (
        ("Caddyfile", "reverse_proxy http://api:8000"),
        (
            "deployments/fargate/modules/ecs/ecs-caddy.tf",
            "reverse_proxy http://api-service:8000",
        ),
    ):
        config = (REPO_ROOT / path).read_text()
        api_block = config.split("handle_path /api* {", maxsplit=1)[1].split(
            upstream, maxsplit=1
        )[0]
        assert block in api_block, path
        assert "respond @internal 404" in api_block, path


def test_storage_route_forwards_only_presigned_object_requests() -> None:
    """The public storage route forwards presigned object requests only."""
    caddyfile = (REPO_ROOT / "Caddyfile").read_text()
    route = caddyfile.split("handle_path /s3/* {", maxsplit=1)[1].split(
        "handle_path /api* {", maxsplit=1
    )[0]
    matcher = route.split("@storage_presigned {", maxsplit=1)[1].split(
        "\n\t\t}", maxsplit=1
    )[0]

    assert "method GET PUT OPTIONS" in matcher
    assert "query X-Amz-Algorithm=AWS4-HMAC-SHA256 X-Amz-Signature=*" in matcher
    assert "not header Authorization *" in matcher
    assert "path_regexp ^/[^/]+/[^/]" in matcher
    assert (
        "not path /{$TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY:tracecat-registry}/*"
        in matcher
    )
    assert "handle @storage_presigned {" in route
    # The fallback 404 sits after the presigned handle, not inside it.
    assert "\t\t}\n\t\trespond 404\n\t}" in route


@pytest.mark.parametrize(
    "compose_file",
    ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.local.yml"],
)
def test_compose_caddy_knows_the_registry_bucket_name(compose_file: str) -> None:
    compose = yaml.safe_load((REPO_ROOT / compose_file).read_text())
    assert (
        "TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY="
        "${TRACECAT__BLOB_STORAGE_BUCKET_REGISTRY:-tracecat-registry}"
    ) in compose["services"]["caddy"]["environment"]
