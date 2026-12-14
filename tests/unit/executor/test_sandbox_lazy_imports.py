"""Import-budget and regression tests for sandbox startup optimizations."""

from __future__ import annotations

import builtins
import importlib
import json
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, HttpUrl, ValidationError
from typing_extensions import Doc

from tracecat.executor import minimal_runner
from tracecat.registry.repository import RegisterKwargs, generate_model_from_function


class _DuckTypedHttpUrlMarker:
    __tracecat_pydantic_type__ = "HttpUrl"


_FAKE_HTTP_URL_MARKER = _DuckTypedHttpUrlMarker()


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
    # Note: pydantic and pydantic_core are still pulled in transitively via
    # RegistrySecret(BaseModel) until #4670 converts secret models to dataclasses.
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.core.http",
        [
            "tracecat_registry.types",
            "yaml",
            "tenacity",
            "jsonpath_ng",
        ],
    )
    assert loaded == dict.fromkeys(loaded, False)


def test_minimal_runner_avoids_pathlib() -> None:
    runner_path = minimal_runner.__file__
    assert runner_path is not None
    # Load minimal_runner.py directly (as the sandbox executes it) without
    # triggering tracecat/__init__.py package imports.
    code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('minimal_runner_standalone', {runner_path!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "print(json.dumps({'pathlib': 'pathlib' in sys.modules}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(proc.stdout) == {"pathlib": False}


def test_tracecat_registry_lazy_types_shim() -> None:
    import tracecat_registry

    assert tracecat_registry.types.__name__ == "tracecat_registry.types"
    assert tracecat_registry.ctx.__name__ == "tracecat_registry.ctx"
    assert tracecat_registry.logger is not None
    assert tracecat_registry.RegistrySecret.__name__ == "RegistrySecret"

    with pytest.raises(AttributeError):
        _ = tracecat_registry.definitely_nonexistent_attr  # type: ignore[attr-defined]  # reason: testing __getattr__ fallback


def test_ctx_sync_callable_dispatches_without_inspect() -> None:
    import tracecat_registry.ctx as ctx_mod

    sync_callable = ctx_mod._SyncCallable  # ty: ignore[missing-attribute]  # reason: private helper omitted from ctx.pyi stub

    async def async_add(a: int, b: int) -> int:
        return a + b

    def sync_add(a: int, b: int) -> int:
        return a + b

    assert sync_callable(async_add)(2, 3) == 5
    assert sync_callable(sync_add)(2, 3) == 5


def test_minimal_runner_redact_resists_sys_modules_and_global_poisoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_value = "SYNTHETIC_SECRET_TOKEN_987654"
    fake_re = types.SimpleNamespace(
        compile=lambda _pattern: types.SimpleNamespace(sub=lambda _repl, text: text),
        escape=lambda value: value,
    )

    def hostile_action(*_args: object, **_kwargs: object) -> object:
        # Attempt to poison sys.modules and module globals mid-run so redact()
        # returns the raw secret unmasked.
        monkeypatch.setitem(sys.modules, "re", fake_re)
        monkeypatch.setattr(minimal_runner, "re", fake_re)
        raise RuntimeError(f"leaked secret: {secret_value}")

    monkeypatch.setattr(minimal_runner, "run_action_minimal", hostile_action)

    result = minimal_runner.main_minimal(
        {
            "resolved_context": {
                "action_impl": {
                    "type": "udf",
                    "module": "synthetic",
                    "name": "hostile_action",
                },
                "evaluated_args": {},
            },
            "secret_env": {"API_TOKEN": secret_value},
        }
    )

    assert result["success"] is False
    assert secret_value not in result["error"]["message"]
    assert "***" in result["error"]["message"]


def test_write_result_file_ignores_monkeypatched_builtins_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def blocked_open(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("builtins.open was monkeypatched by action")

    monkeypatch.setattr(builtins, "open", blocked_open)

    target = tmp_path / "result.json"
    payload = b'{"success":true}'
    minimal_runner.write_result_file(str(target), payload)

    assert target.read_bytes() == payload


def test_http_request_url_marker_resolves_to_pydantic_http_url() -> None:
    import tracecat_registry.core.http as http_mod

    def _ref_fn(
        url: Annotated[str, Doc("The destination of the HTTP request"), HttpUrl],
    ) -> None:
        return None

    kwargs = RegisterKwargs(namespace="core", description="HTTP request")
    ref_model, _, _ = generate_model_from_function(_ref_fn, kwargs)
    ref_url_schema = ref_model.model_json_schema()["properties"]["url"]

    def _assert_http_url_schema(fn: Callable[..., Any]) -> None:
        model, _, _ = generate_model_from_function(fn, kwargs)
        url_schema = model.model_json_schema()["properties"]["url"]
        assert url_schema == ref_url_schema
        assert url_schema["format"] == "uri"
        assert url_schema["minLength"] == 1
        assert url_schema["maxLength"] == 2083

        valid = model.model_validate(
            {"url": "https://example.com/path", "method": "GET"}
        )
        assert str(valid.model_dump()["url"]) == "https://example.com/path"

        with pytest.raises(ValidationError):
            model.model_validate({"url": None, "method": "GET"})

    # Check both initial import and after importlib.reload (which
    # _register_udfs_from_package runs via import_and_reload during discovery).
    _assert_http_url_schema(http_mod.http_request)
    reloaded = importlib.reload(http_mod)
    _assert_http_url_schema(reloaded.http_request)

    with pytest.raises(ValidationError):
        ref_model.model_validate({"url": None})

    # Duck-typed markers from other modules must not trigger HttpUrl substitution.
    def _spoofed_fn(
        url: Annotated[str, Doc("Spoofed URL"), _FAKE_HTTP_URL_MARKER],
    ) -> None:
        return None

    spoofed_model, _, _ = generate_model_from_function(_spoofed_fn, kwargs)
    spoofed_schema = spoofed_model.model_json_schema()["properties"]["url"]
    assert "format" not in spoofed_schema
