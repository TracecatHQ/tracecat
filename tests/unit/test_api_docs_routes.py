"""Tests for prebuilt OpenAPI serving, startup trim/extend, and docs UI gating."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from tracecat import config
from tracecat.api import app as app_module
from tracecat.api.app import _collect_runtime_schema_routes, create_app
from tracecat.auth.enums import AuthType

REPO_ROOT = Path(__file__).resolve().parents[2]


class _ExtensionPingResponse(BaseModel):
    status: str
    region: str


class _ConflictingExtPayload(BaseModel):
    fresh: str


def _generate_baked_spec(spec_path: Path, *, auth_types: str = "basic,oidc") -> None:
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env.pop("TRACECAT__API_DOCS_ENABLED", None)
    env["TRACECAT__AUTH_TYPES"] = auth_types
    env["OIDC_ISSUER"] = "https://issuer.example.com"
    env["OIDC_CLIENT_ID"] = "openapi-client"
    env["OIDC_CLIENT_SECRET"] = "openapi-client-secret"
    env["USER_AUTH_SECRET"] = "openapi-stub-secret"

    result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("app_env", "docs_env", "expected"),
    [
        ("development", None, True),
        ("staging", None, False),
        ("production", None, False),
        ("", None, False),
        ("production", "", False),
        ("development", "", True),
        ("production", "true", True),
        ("staging", "1", True),
        ("development", "false", False),
        ("development", "0", False),
    ],
)
def test_api_docs_enabled_config_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
    app_env: str,
    docs_env: str | None,
    expected: bool,
) -> None:
    """TRACECAT__API_DOCS_ENABLED defaults on only in development and honors explicit overrides."""
    monkeypatch.setenv("TRACECAT__APP_ENV", app_env)
    if docs_env is None:
        monkeypatch.delenv("TRACECAT__API_DOCS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TRACECAT__API_DOCS_ENABLED", docs_env)

    try:
        reloaded = importlib.reload(config)
        assert reloaded.TRACECAT__API_DOCS_ENABLED is expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)


@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        (None, "/app/openapi.json"),
        ("", "/app/openapi.json"),
        ("   ", "/app/openapi.json"),
        ("/custom/openapi.json", "/custom/openapi.json"),
    ],
)
def test_api_openapi_spec_path_config(
    monkeypatch: pytest.MonkeyPatch,
    raw_path: str | None,
    expected: str,
) -> None:
    """TRACECAT__API_OPENAPI_SPEC_PATH falls back to /app/openapi.json when unset or blank."""
    if raw_path is None:
        monkeypatch.delenv("TRACECAT__API_OPENAPI_SPEC_PATH", raising=False)
    else:
        monkeypatch.setenv("TRACECAT__API_OPENAPI_SPEC_PATH", raw_path)

    try:
        reloaded = importlib.reload(config)
        assert reloaded.TRACECAT__API_OPENAPI_SPEC_PATH == expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_prebuilt_openapi_spec_matches_app_openapi_and_skips_in_process_build(
    tmp_path: Path,
) -> None:
    """Generated file equals app.openapi() in production and serves from held bytes without calling app.openapi()."""
    spec_path = tmp_path / "openapi.json"
    _generate_baked_spec(spec_path, auth_types="basic,oidc")

    verify_env = os.environ.copy()
    verify_env["TRACECAT__APP_ENV"] = "production"
    verify_env.pop("TRACECAT__API_DOCS_ENABLED", None)
    verify_env["TRACECAT__AUTH_TYPES"] = "basic,oidc"
    verify_env["OIDC_ISSUER"] = "https://issuer.example.com"
    verify_env["OIDC_CLIENT_ID"] = "openapi-client"
    verify_env["OIDC_CLIENT_SECRET"] = "openapi-client-secret"
    verify_env["USER_AUTH_SECRET"] = "openapi-stub-secret"
    verify_env["TRACECAT__API_OPENAPI_SPEC_PATH"] = str(spec_path)
    verify_script = """
import json
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tracecat.api.openapi_spec import OpenAPIOpenIDStub

spec_path = Path(__import__("os").environ["TRACECAT__API_OPENAPI_SPEC_PATH"])
file_spec = json.loads(spec_path.read_bytes())
assert "/openapi.json" not in file_spec["paths"]

with (
    patch("tracecat.auth.oidc.OpenID", OpenAPIOpenIDStub),
    patch.object(
        FastAPI,
        "openapi",
        side_effect=AssertionError("FastAPI.openapi() must not be called when prebuilt spec is loaded"),
    ),
):
    from tracecat.api.app import app

    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None

    client = TestClient(app)
    for path in ("/docs", "/docs/oauth2-redirect", "/redoc"):
        assert client.get(path).status_code == 404, f"expected 404 for {path}"

    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "public, max-age=300"
    served_spec = response.json()
    assert served_spec == file_spec
    assert app.openapi_schema is None

in_process_spec = app.openapi()
assert served_spec == in_process_spec
assert list(served_spec["paths"].keys()) == list(in_process_spec["paths"].keys())
"""
    verify_result = subprocess.run(
        [sys.executable, "-c", verify_script],
        cwd=REPO_ROOT,
        env=verify_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert verify_result.returncode == 0, verify_result.stdout + verify_result.stderr


def test_prebuilt_openapi_trims_extra_baked_auth_routes_without_calling_app_openapi(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Runtime basic-only app trims OIDC paths from a baked basic,oidc file and never calls app.openapi()."""
    spec_path = tmp_path / "openapi.json"
    _generate_baked_spec(spec_path, auth_types="basic,oidc")

    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC})
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(spec_path))

    info_logs: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app_module.logger,
        "info",
        lambda msg, **kwargs: info_logs.append((msg, kwargs)),
    )

    with patch.object(
        FastAPI,
        "openapi",
        side_effect=AssertionError(
            "FastAPI.openapi() must not be called when trimming baked spec"
        ),
    ):
        app = create_app()
        ready_logs = [
            entry for entry in info_logs if entry[0] == "Prebuilt OpenAPI spec ready"
        ]
        assert len(ready_logs) == 1
        assert ready_logs[0][1]["dropped_paths"] == 2
        assert ready_logs[0][1]["added_paths"] == 0

        client = TestClient(app)
        response = client.get("/openapi.json")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "public, max-age=300"
        served_spec = response.json()
        assert app.openapi_schema is None

    # Compare served spec against full in-process app.openapi() for the same basic-only app.
    runtime_spec = app.openapi()
    assert served_spec["paths"] == runtime_spec["paths"]
    assert list(served_spec["paths"].keys()) == list(runtime_spec["paths"].keys())
    assert not any(path.startswith("/auth/oauth") for path in served_spec["paths"])

    # Runtime components must be a subset of served components with equal definitions
    # (unused schemas from trimmed routes may remain).
    for name, schema in runtime_spec["components"]["schemas"].items():
        assert served_spec["components"]["schemas"][name] == schema


def test_prebuilt_openapi_extends_with_runtime_extension_router_without_full_build(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Runtime extension routers absent from the baked file are merged without calling app.openapi()."""
    spec_path = tmp_path / "openapi.json"
    baseline_app = create_app()
    runtime_routes, _ = _collect_runtime_schema_routes(baseline_app)
    baked_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Tracecat API", "version": "1"},
        "servers": [{"url": "/api"}],
        "paths": {
            path: {
                method: {"summary": f"{method} {path}"} for method in sorted(methods)
            }
            for path, methods in sorted(runtime_routes.items())
        },
        "components": {"schemas": {}},
    }
    spec_path.write_text(json.dumps(baked_spec))

    ext_router = APIRouter(prefix="/cloud-ext", tags=["cloud"])

    @ext_router.get("/ping")
    async def ext_ping() -> _ExtensionPingResponse:
        return _ExtensionPingResponse(status="ok", region="us")

    monkeypatch.setattr(
        app_module,
        "include_api_extension_routers",
        lambda target_app: target_app.include_router(ext_router),
    )
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(spec_path))

    info_logs: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app_module.logger,
        "info",
        lambda msg, **kwargs: info_logs.append((msg, kwargs)),
    )

    with patch.object(
        FastAPI,
        "openapi",
        side_effect=AssertionError(
            "FastAPI.openapi() must not be called when extending baked spec"
        ),
    ):
        app = create_app()
        ready_logs = [
            entry for entry in info_logs if entry[0] == "Prebuilt OpenAPI spec ready"
        ]
        assert len(ready_logs) == 1
        assert ready_logs[0][1]["dropped_paths"] == 0
        assert ready_logs[0][1]["added_paths"] == 1

        client = TestClient(app)
        response = client.get("/openapi.json")
        assert response.status_code == 200
        payload = response.json()
        assert "/cloud-ext/ping" in payload["paths"]
        assert "get" in payload["paths"]["/cloud-ext/ping"]
        assert "_ExtensionPingResponse" in payload["components"]["schemas"]
        assert app.openapi_schema is None


def test_prebuilt_openapi_falls_back_on_component_name_conflict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A component schema name collision with a differing definition falls back with one warning."""
    spec_path = tmp_path / "openapi.json"
    baseline_app = create_app()
    runtime_routes, _ = _collect_runtime_schema_routes(baseline_app)
    baked_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Tracecat API", "version": "1"},
        "servers": [{"url": "/api"}],
        "paths": {
            path: {
                method: {"summary": f"{method} {path}"} for method in sorted(methods)
            }
            for path, methods in sorted(runtime_routes.items())
        },
        "components": {
            "schemas": {
                "_ConflictingExtPayload": {
                    "title": "_ConflictingExtPayload",
                    "type": "object",
                    "properties": {"stale": {"type": "integer"}},
                }
            }
        },
    }
    spec_path.write_text(json.dumps(baked_spec))

    ext_router = APIRouter(prefix="/cloud-ext")

    @ext_router.get("/conflict")
    async def ext_conflict() -> _ConflictingExtPayload:
        return _ConflictingExtPayload(fresh="yes")

    monkeypatch.setattr(
        app_module,
        "include_api_extension_routers",
        lambda target_app: target_app.include_router(ext_router),
    )
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(spec_path))

    warnings: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app_module.logger,
        "warning",
        lambda msg, **kwargs: warnings.append((msg, kwargs)),
    )

    app = create_app()
    assert len(warnings) == 1
    assert "merge conflict" in warnings[0][0]
    assert warnings[0][1]["conflict"] == "components.schemas._ConflictingExtPayload"
    assert app.openapi_schema is None

    client = TestClient(app)
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    payload = response.json()
    assert "/cloud-ext/conflict" in payload["paths"]
    assert (
        "fresh"
        in payload["components"]["schemas"]["_ConflictingExtPayload"]["properties"]
    )
    assert app.openapi_schema is not None


def test_truncated_prebuilt_openapi_falls_back_with_startup_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Truncated or invalid JSON at the prebuilt path logs one warning and falls back to app.openapi()."""
    corrupt_path = tmp_path / "truncated.json"
    corrupt_path.write_text('{"openapi": "3.1.0", "paths": {')

    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(corrupt_path))

    warnings: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app_module.logger,
        "warning",
        lambda msg, **kwargs: warnings.append((msg, kwargs)),
    )

    app = create_app()
    assert len(warnings) == 1
    assert "could not be parsed" in warnings[0][0]
    assert warnings[0][1]["path"] == str(corrupt_path)

    client = TestClient(app)
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    payload = response.json()
    assert payload["openapi"].startswith("3.")
    assert "/health" in payload["paths"]
    assert app.openapi_schema is not None


def test_openapi_spec_cli_preserves_explicitly_empty_auth_types(
    tmp_path: Path,
) -> None:
    """Explicit TRACECAT__AUTH_TYPES='' uses runtime default (basic only) instead of injecting oidc."""
    spec_path = tmp_path / "openapi-empty-auth.json"
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env["TRACECAT__AUTH_TYPES"] = ""

    result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    spec = json.loads(spec_path.read_text())
    assert "/auth/login" in spec["paths"]
    assert not any(path.startswith("/auth/oauth") for path in spec["paths"])


def test_missing_prebuilt_openapi_falls_back_with_startup_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Missing prebuilt spec logs one warning at startup and falls back to app.openapi()."""
    missing_path = tmp_path / "does-not-exist.json"
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(missing_path))

    warnings: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app_module.logger,
        "warning",
        lambda msg, **kwargs: warnings.append((msg, kwargs)),
    )

    app = create_app()
    assert len(warnings) == 1
    assert "not available" in warnings[0][0]
    assert warnings[0][1]["path"] == str(missing_path)

    client = TestClient(app)
    for path in ("/docs", "/docs/oauth2-redirect", "/redoc"):
        assert client.get(path).status_code == 404

    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    payload = response.json()
    assert payload["openapi"].startswith("3.")
    assert "/health" in payload["paths"]
    assert "/openapi.json" not in payload["paths"]
    assert app.openapi_schema is not None


def test_docs_and_openapi_routes_return_200_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enabling TRACECAT__API_DOCS_ENABLED serves Swagger UI, ReDoc, and in-process OpenAPI."""
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", True)

    app = create_app()
    assert app.openapi_url == "/openapi.json"
    assert app.docs_url == "/docs"
    assert app.redoc_url == "/redoc"

    client = TestClient(app)
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    openapi_response = client.get("/openapi.json")
    assert openapi_response.status_code == 200
    payload = openapi_response.json()
    assert "openapi" in payload
    assert "/health" in payload["paths"]


def test_generate_openapi_script_succeeds_with_docs_routes_disabled(
    tmp_path: Path,
) -> None:
    """Frontend OpenAPI generation script still works when HTTP docs UIs are off."""
    output_path = tmp_path / "openapi.json"
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env["TRACECAT__API_DOCS_ENABLED"] = "false"

    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "openapi" / "generate_openapi.py"),
            str(output_path),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    spec = json.loads(output_path.read_text())
    assert spec["openapi"].startswith("3.")
    assert "/health" in spec["paths"]


def test_prebuilt_openapi_rewrites_servers_for_custom_root_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Serving a baked /api spec under a custom TRACECAT__API_ROOT_PATH updates servers at startup."""
    spec_path = tmp_path / "openapi.json"
    baseline_app = create_app()
    runtime_routes, _ = _collect_runtime_schema_routes(baseline_app)
    baked_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Tracecat API", "version": "1"},
        "servers": [{"url": "/api"}],
        "paths": {
            path: {
                method: {"summary": f"{method} {path}"} for method in sorted(methods)
            }
            for path, methods in sorted(runtime_routes.items())
        },
    }
    spec_path.write_text(json.dumps(baked_spec))

    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(spec_path))
    monkeypatch.setattr(config, "TRACECAT__API_ROOT_PATH", "/custom-api")

    with patch.object(
        FastAPI,
        "openapi",
        side_effect=AssertionError(
            "FastAPI.openapi() must not be called for matching prebuilt spec"
        ),
    ):
        app = create_app()
        client = TestClient(app)
        response = client.get("/openapi.json")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["cache-control"] == "public, max-age=300"
        payload = response.json()
        assert payload["servers"] == [{"url": "/custom-api"}]
        assert set(payload["paths"].keys()) == set(baked_spec["paths"].keys())
        assert app.openapi_schema is None


@pytest.mark.parametrize(
    ("compose_name", "expected_value"),
    [
        ("docker-compose.yml", "${TRACECAT__API_DOCS_ENABLED:-false}"),
        ("docker-compose.local.yml", "${TRACECAT__API_DOCS_ENABLED:-false}"),
        ("docker-compose.dev.yml", "${TRACECAT__API_DOCS_ENABLED:-true}"),
    ],
)
def test_compose_forwards_api_docs_enabled_to_api_service(
    compose_name: str,
    expected_value: str,
) -> None:
    """Docker Compose forwards TRACECAT__API_DOCS_ENABLED under services.api.environment."""
    compose_data = yaml.safe_load((REPO_ROOT / compose_name).read_text())
    api_env = compose_data["services"]["api"]["environment"]
    assert api_env["TRACECAT__API_DOCS_ENABLED"] == expected_value
