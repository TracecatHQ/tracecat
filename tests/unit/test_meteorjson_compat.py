"""Compatibility tests for replacing orjson with the meteorjson fork."""

from __future__ import annotations

import importlib
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import meteorjson
import meteorjson as orjson
import pytest
from fastapi.responses import ORJSONResponse
from pydantic import BaseModel

from tracecat.executor import minimal_runner
from tracecat.sandbox.wrapper import WRAPPER_SCRIPT

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_orjson_import_redirects_to_meteorjson() -> None:
    """The meteorjson-orjson .pth hook redirects bare `import orjson`."""
    imported = importlib.import_module("orjson")
    assert imported is meteorjson
    assert imported.__name__ == "meteorjson"
    assert sys.modules["orjson"] is meteorjson


def test_fastapi_orjson_response_uses_meteorjson() -> None:
    """FastAPI ORJSONResponse serializes payloads through meteorjson."""
    response = ORJSONResponse({"status": "ok", "count": 3})
    assert response.body == b'{"status":"ok","count":3}'


def test_meteorjson_used_api_surface_and_exceptions() -> None:
    """All flags and exceptions Tracecat relies on work identically."""

    @dataclass
    class Sample:
        name: str
        created_at: datetime

    sample = Sample(name="alert", created_at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    encoded = orjson.dumps(
        {1: sample},
        option=(
            orjson.OPT_SORT_KEYS
            | orjson.OPT_INDENT_2
            | orjson.OPT_NON_STR_KEYS
            | orjson.OPT_SERIALIZE_DATACLASS
            | orjson.OPT_UTC_Z
            | orjson.OPT_APPEND_NEWLINE
        ),
    )
    assert encoded.endswith(b"\n")
    decoded = orjson.loads(encoded)
    assert decoded == {"1": {"name": "alert", "created_at": "2026-12-10T12:00:00Z"}}

    # Verify passthrough flags exist and trigger default callback
    seen: list[object] = []

    def default(obj: object) -> str:
        seen.append(obj)
        return "custom"

    passthrough = orjson.dumps(
        sample,
        default=default,
        option=orjson.OPT_PASSTHROUGH_DATACLASS | orjson.OPT_PASSTHROUGH_DATETIME,
    )
    assert passthrough == b'"custom"'
    assert seen == [sample]

    with pytest.raises(orjson.JSONDecodeError):
        orjson.loads(b"{not valid json")

    with pytest.raises(orjson.JSONEncodeError):
        orjson.dumps(object())


def test_minimal_runner_activates_orjson_shim_without_site_pth() -> None:
    """Under -S (no .pth processing), minimal_runner still activates the shim."""
    site_packages = next(p for p in sys.path if p.endswith("site-packages"))
    probe = (
        "import importlib.util, sys\n"
        f"sys.path.insert(0, {site_packages!r})\n"
        f"spec = importlib.util.spec_from_file_location('mr', {minimal_runner.__file__!r})\n"
        "assert spec is not None and spec.loader is not None\n"
        "mr = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mr)\n"
        "import meteorjson, orjson\n"
        "assert orjson is meteorjson, (orjson, meteorjson)\n"
        "print(orjson.__name__)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-S", "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.stdout.strip() == "meteorjson"


def test_sandbox_wrapper_activates_orjson_shim_without_site_pth() -> None:
    """Under -S (no .pth processing), wrapper._init_tracecat_context activates the shim."""
    site_packages = next(p for p in sys.path if p.endswith("site-packages"))
    probe = (
        "import sys\n"
        f"sys.path.insert(0, {site_packages!r})\n"
        "ns = {}\n"
        f"exec({WRAPPER_SCRIPT!r}, ns)\n"
        "ns['_init_tracecat_context']()\n"
        "import meteorjson, orjson\n"
        "assert orjson is meteorjson, (orjson, meteorjson)\n"
        "print(orjson.__name__)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-S", "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.stdout.strip() == "meteorjson"


def test_lockfile_excludes_upstream_orjson() -> None:
    """Guard against upstream orjson re-entering pyproject.toml or uv.lock."""
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    excluded = pyproject.get("tool", {}).get("uv", {}).get("exclude-dependencies", [])
    assert "orjson" in excluded

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    package_names = {pkg["name"] for pkg in lock.get("package", [])}
    assert "orjson" not in package_names
    assert "meteorjson" in package_names
    assert "meteorjson-orjson" in package_names


def test_preupgrade_artifact_with_legacy_orjson_still_resolves_to_meteorjson(
    tmp_path: Path,
) -> None:
    """A PYTHONPATH artifact carrying legacy `orjson` cannot shadow meteorjson."""
    fake_artifact = tmp_path / "legacy_artifact"
    fake_artifact.mkdir()
    (fake_artifact / "orjson.py").write_text(
        "raise AssertionError('legacy orjson on PYTHONPATH should be shadowed')\n",
        encoding="utf-8",
    )

    class _Item(BaseModel):
        label: str

    @dataclass
    class _Record:
        at: datetime
        item: _Item

    # Verify minimal_runner serializes datetime, dataclass, and Pydantic results.
    encoded = minimal_runner.json_dumps(
        {
            "success": True,
            "result": _Record(
                at=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
                item=_Item(label="ok"),
            ),
        }
    )
    assert orjson.loads(encoded) == {
        "success": True,
        "result": {"at": "2026-12-10T12:00:00+00:00", "item": {"label": "ok"}},
    }

    # Subprocess with legacy artifact on PYTHONPATH must resolve `import orjson`
    # to site-packages' meteorjson via `_OrjsonFinder` at sys.meta_path[0].
    probe = (
        "import importlib.util, meteorjson, orjson\n"
        "assert orjson is meteorjson\n"
        f"spec = importlib.util.spec_from_file_location('mr', {minimal_runner.__file__!r})\n"
        "assert spec is not None and spec.loader is not None\n"
        "mr = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mr)\n"
        "from dataclasses import dataclass\n"
        "from datetime import UTC, datetime\n"
        "@dataclass\n"
        "class D: at: datetime\n"
        "raw = mr.json_dumps({'d': D(at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC))})\n"
        "assert orjson.loads(raw) == {'d': {'at': '2026-12-10T00:00:00+00:00'}}\n"
        "print(orjson.__name__)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env={"PYTHONPATH": str(fake_artifact)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.stdout.strip() == "meteorjson"
