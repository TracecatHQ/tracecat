"""Import-budget and regression tests for sandbox startup optimizations."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from pydantic import BaseModel


def _imported_modules_in_subprocess(
    import_stmt: str, probes: list[str]
) -> dict[str, bool]:
    """Run an import in a clean Python process and report which probes loaded."""
    code = (
        "import json, sys\n"
        f"{import_stmt}\n"
        f"probes = {probes!r}\n"
        "print(json.dumps({name: (name in sys.modules) for name in probes}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def test_config_loads_no_pydantic_or_pydantic_core() -> None:
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.config",
        ["pydantic", "pydantic_core"],
    )
    assert loaded == {"pydantic": False, "pydantic_core": False}

    from tracecat_registry.integrations.minio import _to_jsonable_python

    class _Item(BaseModel):
        a: int
        b: str | None = None

    assert _to_jsonable_python(_Item(a=1)) == {"a": 1}
    assert _to_jsonable_python({"a": 1, "unknown": object()}) == {
        "a": 1,
        "unknown": None,
    }


def test_core_transform_import_budget() -> None:
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.core.transform",
        [
            "pydantic",
            "pydantic_core",
            "tracecat_registry.types",
            "yaml",
            "jsonpath_ng",
            "tracecat_registry._internal.models",
        ],
    )
    assert loaded == dict.fromkeys(loaded, False)


def test_core_http_import_budget() -> None:
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.core.http",
        [
            "pydantic",
            "pydantic_core",
            "tracecat_registry._internal.models",
            "tracecat_registry.types",
            "yaml",
            "tenacity",
            "jsonpath_ng",
        ],
    )
    assert loaded == dict.fromkeys(loaded, False)


def test_tracecat_registry_lazy_types_shim() -> None:
    import tracecat_registry

    assert tracecat_registry.types.__name__ == "tracecat_registry.types"
    assert tracecat_registry.ctx.__name__ == "tracecat_registry.ctx"
    assert tracecat_registry.logger is not None
    assert tracecat_registry.RegistrySecret.__name__ == "RegistrySecret"

    with pytest.raises(AttributeError):
        _ = tracecat_registry.definitely_nonexistent_attr  # type: ignore[attr-defined]  # reason: testing __getattr__ fallback
