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
import orjson
import pytest
from fastapi.responses import ORJSONResponse
from pydantic import BaseModel

from tracecat.executor import minimal_runner

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_orjson_import_redirects_to_meteorjson() -> None:
    """The meteorjson-orjson .pth hook redirects bare `import orjson`."""
    imported = importlib.import_module("orjson")
    assert imported is meteorjson
    assert imported.__name__ == "meteorjson"
    assert sys.modules["orjson"] is meteorjson


def test_fresh_interpreter_redirects_orjson_to_meteorjson() -> None:
    """A normal Python interpreter resolves `import orjson` to meteorjson via .pth."""
    probe = (
        "import meteorjson, orjson\n"
        "assert orjson is meteorjson, (orjson, meteorjson)\n"
        "print(f'{orjson.__name__} {orjson.__version__}')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert proc.stdout.strip() == f"meteorjson {meteorjson.__version__}"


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


def test_lockfile_and_dockerfile_pin_meteorjson_and_exclude_orjson() -> None:
    """Guard against upstream orjson re-entering uv.lock or Dockerfile drifting."""
    pyproject = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    excluded = pyproject.get("tool", {}).get("uv", {}).get("exclude-dependencies", [])
    assert "orjson" in excluded

    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    packages = {pkg["name"]: pkg for pkg in lock.get("package", [])}
    assert "orjson" not in packages
    assert "meteorjson" in packages
    assert "meteorjson-orjson" in packages

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    _, after_stage = dockerfile.split("AS sandbox-rootfs", 1)
    sandbox_stage = after_stage.split("\nFROM ", 1)[0]
    assert f"meteorjson=={packages['meteorjson']['version']}" in sandbox_stage
    assert (
        f"meteorjson-orjson=={packages['meteorjson-orjson']['version']}"
        in sandbox_stage
    )

    requirements_block = sandbox_stage.split('req="$(mktemp)"', 1)[1].split(
        '> "${req}"', 1
    )[0]
    meteorjson_req, shim_req = requirements_block.split(
        f"meteorjson-orjson=={packages['meteorjson-orjson']['version']}", 1
    )
    assert f"meteorjson=={packages['meteorjson']['version']}" in meteorjson_req

    # Verify the two cp312 manylinux wheel hashes (x86_64 and aarch64) and the
    # meteorjson-orjson wheel hash from uv.lock are attached to the right entries.
    meteorjson_wheels = packages["meteorjson"].get("wheels", [])
    cp312_manylinux_hashes = [
        wheel["hash"]
        for wheel in meteorjson_wheels
        if "-cp312-cp312-manylinux" in wheel["url"]
        and (
            wheel["url"].endswith("_x86_64.whl")
            or wheel["url"].endswith("_aarch64.whl")
        )
    ]
    assert len(cp312_manylinux_hashes) == 2
    for wheel_hash in cp312_manylinux_hashes:
        assert f"--hash={wheel_hash}" in meteorjson_req

    shim_wheels = packages["meteorjson-orjson"].get("wheels", [])
    assert len(shim_wheels) == 1
    assert f"--hash={shim_wheels[0]['hash']}" in shim_req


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
