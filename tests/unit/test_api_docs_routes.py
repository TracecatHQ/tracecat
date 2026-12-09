"""Tests for prebuilt OpenAPI serving, startup validation, build-time check, and docs UI gating."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from tracecat import config
from tracecat.api import app as app_module
from tracecat.api.app import _effective_schema_paths, create_app
from tracecat.auth.enums import AuthType

REPO_ROOT = Path(__file__).resolve().parents[2]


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
    """Generated file equals app.openapi() in production and serves from disk without calling app.openapi()."""
    spec_path = tmp_path / "openapi.json"
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env.pop("TRACECAT__API_DOCS_ENABLED", None)
    env["TRACECAT__AUTH_TYPES"] = "basic,oidc"
    env["OIDC_ISSUER"] = "https://issuer.example.com"
    env["OIDC_CLIENT_ID"] = "openapi-client"
    env["OIDC_CLIENT_SECRET"] = "openapi-client-secret"
    env["USER_AUTH_SECRET"] = "openapi-stub-secret"

    gen_result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert gen_result.returncode == 0, gen_result.stdout + gen_result.stderr

    # Verify serving and exact equivalence in a clean production-configured process.
    verify_env = env.copy()
    verify_env["TRACECAT__API_OPENAPI_SPEC_PATH"] = str(spec_path)
    verify_script = """
import json
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from tracecat.api.openapi_spec import OpenAPIOpenIDStub

spec_path = Path(__import__("os").environ["TRACECAT__API_OPENAPI_SPEC_PATH"])
file_bytes = spec_path.read_bytes()
file_spec = json.loads(file_bytes)
assert "/openapi.json" not in file_spec["paths"]

with patch("tracecat.auth.oidc.OpenID", OpenAPIOpenIDStub):
    from tracecat.api.app import app

assert app.openapi_url is None
assert app.docs_url is None
assert app.redoc_url is None

# Patch app.openapi to raise while serving from disk, proving zero in-process build.
original_openapi = app.openapi
def _forbid_openapi():
    raise AssertionError("app.openapi() must not be called when prebuilt spec matches")
app.openapi = _forbid_openapi

client = TestClient(app)
for path in ("/docs", "/docs/oauth2-redirect", "/redoc"):
    assert client.get(path).status_code == 404, f"expected 404 for {path}"

response = client.get("/openapi.json")
assert response.status_code == 200
assert response.headers["content-type"].startswith("application/json")
assert response.headers["cache-control"] == "public, max-age=300"
assert response.content == file_bytes
assert app.openapi_schema is None

app.openapi = original_openapi
in_process_spec = app.openapi()
assert file_spec == in_process_spec
assert list(file_spec["paths"].keys()) == list(in_process_spec["paths"].keys())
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


def test_prebuilt_openapi_falls_back_when_auth_routes_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When runtime auth routes differ from the baked file, startup warns with counts and falls back."""
    spec_path = tmp_path / "openapi.json"
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env.pop("TRACECAT__API_DOCS_ENABLED", None)
    env["TRACECAT__AUTH_TYPES"] = "basic,oidc"
    env["OIDC_ISSUER"] = "https://issuer.example.com"
    env["OIDC_CLIENT_ID"] = "openapi-client"
    env["OIDC_CLIENT_SECRET"] = "openapi-client-secret"
    env["USER_AUTH_SECRET"] = "openapi-stub-secret"

    gen_result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert gen_result.returncode == 0, gen_result.stdout + gen_result.stderr

    # Pin runtime auth types to basic-only so the mismatch does not depend on the test env.
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC})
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
    assert "do not match running app" in warnings[0][0]
    extra_paths = warnings[0][1]["extra_paths"]
    assert isinstance(extra_paths, int) and extra_paths > 0
    assert app.openapi_schema is None

    client = TestClient(app)
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    payload = response.json()
    assert set(payload["paths"].keys()) == _effective_schema_paths(app)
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


def test_openapi_spec_cli_check_mode_detects_match_and_drift(
    tmp_path: Path,
) -> None:
    """`python -m tracecat.api.openapi_spec --check` passes on matching spec and fails on drift."""
    spec_path = tmp_path / "openapi.json"
    env = os.environ.copy()
    env["TRACECAT__APP_ENV"] = "production"
    env["TRACECAT__API_DOCS_ENABLED"] = "false"
    env["TRACECAT__AUTH_TYPES"] = "basic,oidc"
    env["OIDC_ISSUER"] = "https://issuer.example.com"
    env["OIDC_CLIENT_ID"] = "openapi-client"
    env["OIDC_CLIENT_SECRET"] = "openapi-client-secret"
    env["USER_AUTH_SECRET"] = "openapi-stub-secret"

    gen_result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert gen_result.returncode == 0, gen_result.stdout + gen_result.stderr

    ok_result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", "--check", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ok_result.returncode == 0, ok_result.stdout + ok_result.stderr

    # Mutate the baked spec and confirm --check exits non-zero.
    mutated = json.loads(spec_path.read_text())
    mutated["paths"].pop("/health", None)
    spec_path.write_text(json.dumps(mutated))

    drift_result = subprocess.run(
        [sys.executable, "-m", "tracecat.api.openapi_spec", "--check", str(spec_path)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert drift_result.returncode != 0
    assert "does not match" in drift_result.stderr

    # Missing file must also exit non-zero.
    missing_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tracecat.api.openapi_spec",
            "--check",
            str(tmp_path / "missing.json"),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert missing_result.returncode != 0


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
    assert "Prebuilt OpenAPI spec not found" in warnings[0][0]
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
    baked_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Tracecat API", "version": "1"},
        "servers": [{"url": "/api"}],
        "paths": {path: {} for path in sorted(_effective_schema_paths(baseline_app))},
    }
    spec_path.write_text(json.dumps(baked_spec))

    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)
    monkeypatch.setattr(config, "TRACECAT__API_OPENAPI_SPEC_PATH", str(spec_path))
    monkeypatch.setattr(config, "TRACECAT__API_ROOT_PATH", "/custom-api")

    app = create_app()

    def _forbid_openapi() -> dict[str, Any]:
        raise AssertionError(
            "app.openapi() must not be called for matching prebuilt spec"
        )

    app.openapi = _forbid_openapi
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
