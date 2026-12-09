"""Tests for gating FastAPI OpenAPI and interactive docs routes."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tracecat import config
from tracecat.api.app import create_app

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


def test_docs_and_openapi_routes_return_404_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabling API docs unmounts OpenAPI/Swagger/ReDoc routes and avoids schema generation."""
    monkeypatch.setattr(config, "TRACECAT__API_DOCS_ENABLED", False)

    app = create_app()
    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None

    client = TestClient(app)
    for path in ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"):
        assert client.get(path).status_code == 404

    assert app.openapi_schema is None


def test_docs_and_openapi_routes_return_200_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enabling API docs serves OpenAPI schema and Swagger/ReDoc UI routes."""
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
    """Offline OpenAPI schema generation works even when HTTP docs routes are off."""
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
