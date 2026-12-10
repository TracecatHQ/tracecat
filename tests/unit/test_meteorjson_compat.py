"""Compatibility tests for replacing orjson with the meteorjson fork."""

from __future__ import annotations

import importlib
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

import meteorjson
import meteorjson as orjson
import pytest
from fastapi.responses import ORJSONResponse

from tracecat.executor import minimal_runner
from tracecat.sandbox.wrapper import WRAPPER_SCRIPT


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
