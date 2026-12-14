"""Unit tests for lazy sandbox imports, PEP 562 shims, and schema parity."""

from __future__ import annotations

import builtins
import functools
import importlib
import inspect
import json
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import HttpUrl, ValidationError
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


def test_core_transform_defers_heavy_imports() -> None:
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.core.transform",
        [
            "pydantic",
            "jsonpath_ng",
            "meteorjson",
            "tracecat_registry.types",
            "tracecat_registry.ctx",
            "tracecat_registry._internal.models",
            "tracecat_registry._internal.safe_lambda",
            "tracecat_registry._internal.flatten",
        ],
    )
    assert loaded == dict.fromkeys(loaded, False)


def test_core_http_defers_heavy_imports() -> None:
    loaded = _imported_modules_in_subprocess(
        "import tracecat_registry.core.http",
        [
            "pydantic",
            "yaml",
            "tenacity",
            "jsonpath_ng",
            "tracecat_registry.types",
            "tracecat_registry.ctx",
            "tracecat_registry._internal.models",
            "tracecat_registry._internal.safe_lambda",
        ],
    )
    assert loaded == dict.fromkeys(loaded, False)


def test_models_defers_validator_and_oauth_build() -> None:
    code = (
        "import json\n"
        "import tracecat_registry._internal.models as models\n"
        "models.RegistrySecret(name='demo', keys=['API_KEY'])\n"
        "print(json.dumps({\n"
        "    'validator_materialized': 'RegistrySecretTypeValidator' in models.__dict__,\n"
        "    'oauth_model_built': models.RegistryOAuthSecret.__pydantic_complete__,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    assert data["validator_materialized"] is False
    assert data["oauth_model_built"] is False


def test_minimal_runner_defers_stdlib_imports() -> None:
    runner_path = minimal_runner.__file__
    assert runner_path is not None
    # Load minimal_runner.py directly (as the sandbox executes it) without
    # triggering tracecat/__init__.py package imports.
    code = (
        "import importlib.util, json, sys\n"
        f"spec = importlib.util.spec_from_file_location('minimal_runner_standalone', {runner_path!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "probes = ['pathlib']\n"
        "bound = ['inspect', 'pathlib']\n"
        "print(json.dumps({\n"
        "    'sys_modules': {name: (name in sys.modules) for name in probes},\n"
        "    'module_dict': {name: (name in mod.__dict__) for name in bound},\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    assert data["sys_modules"] == {"pathlib": False}
    assert data["module_dict"] == dict.fromkeys(data["module_dict"], False)


def test_tracecat_registry_lazy_getattr_shims() -> None:
    import tracecat_registry

    assert (
        hasattr(tracecat_registry.types, "ActionType")
        or tracecat_registry.types.__name__ == "tracecat_registry.types"
    )
    assert tracecat_registry.ctx.__name__ == "tracecat_registry.ctx"
    assert tracecat_registry.logger is not None
    assert tracecat_registry.RegistrySecret.__name__ == "RegistrySecret"

    with pytest.raises(AttributeError):
        _ = tracecat_registry.definitely_nonexistent_attr  # type: ignore[attr-defined]  # reason: testing __getattr__ fallback


def test_core_http_tls_secret_metadata_parity() -> None:
    import tracecat_registry
    from tracecat_registry import RegistrySecret
    from tracecat_registry.core import http

    assert not hasattr(tracecat_registry, "_register_udf")

    expected = [
        RegistrySecret(
            name="mtls",
            keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
            optional=True,
            secret_type="mtls",
        ).model_dump(),
        RegistrySecret(
            name="ca_cert",
            keys=["CA_CERTIFICATE"],
            optional=True,
            secret_type="ca_cert",
        ).model_dump(),
    ]

    req_secrets = getattr(http.http_request, "__tracecat_udf_kwargs")["secrets"]
    poll_secrets = getattr(http.http_poll, "__tracecat_udf_kwargs")["secrets"]
    assert req_secrets == expected
    assert poll_secrets == expected
    # Each action must receive fresh dicts and key lists (no shared mutable state).
    assert req_secrets is not poll_secrets
    assert req_secrets[0] is not poll_secrets[0]
    assert req_secrets[0]["keys"] is not poll_secrets[0]["keys"]
    assert req_secrets[1] is not poll_secrets[1]
    assert req_secrets[1]["keys"] is not poll_secrets[1]["keys"]


def test_core_http_secrets_and_lazy_config_shims() -> None:
    import tracecat_registry
    from tracecat_registry import RegistrySecret
    from tracecat_registry.core import http
    from tracecat_registry.core.http import ca_cert_secret, mtls_secret

    assert "mtls_secret" in dir(http)
    assert "ca_cert_secret" in dir(http)
    assert isinstance(mtls_secret, RegistrySecret)
    assert isinstance(ca_cert_secret, RegistrySecret)
    assert http.mtls_secret is mtls_secret
    assert http.ca_cert_secret is ca_cert_secret
    assert mtls_secret.name == "mtls"
    assert ca_cert_secret.name == "ca_cert"
    assert isinstance(http.TRACECAT__MAX_UPLOAD_FILES_COUNT, int)
    assert isinstance(http.TRACECAT__MAX_FILE_SIZE_BYTES, int)
    assert isinstance(http.TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES, int)

    reloaded = importlib.reload(http)
    assert "mtls_secret" not in reloaded.__dict__
    assert "ca_cert_secret" not in reloaded.__dict__
    assert isinstance(reloaded.mtls_secret, RegistrySecret)
    assert isinstance(reloaded.ca_cert_secret, RegistrySecret)
    assert reloaded.mtls_secret is not mtls_secret
    assert reloaded.mtls_secret == mtls_secret
    assert reloaded.ca_cert_secret is not ca_cert_secret
    assert reloaded.ca_cert_secret == ca_cert_secret

    validated = tracecat_registry.RegistrySecretTypeValidator.validate_python(
        {"name": "ca_cert", "keys": ["CA_CERTIFICATE"], "secret_type": "ca_cert"}
    )
    assert isinstance(validated, RegistrySecret)

    with pytest.raises(AttributeError):
        _ = http.definitely_nonexistent_attr  # type: ignore[attr-defined]  # reason: testing __getattr__ fallback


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


def test_is_coroutine_function_handles_plain_marked_wrapped_and_partial() -> None:
    def plain_sync(x: int) -> int:
        return x

    async def plain_async(x: int) -> int:
        return x

    @inspect.markcoroutinefunction
    def marked_fn(x: int) -> int:
        return x

    @functools.wraps(plain_async)
    def wrapped_async(x: int):
        return plain_async(x)

    for candidate in (
        plain_sync,
        plain_async,
        marked_fn,
        wrapped_async,
        functools.partial(plain_async, 1),
        functools.partial(marked_fn, 1),
        functools.partial(plain_sync, 1),
    ):
        assert minimal_runner._is_coroutine_function(
            candidate
        ) is inspect.iscoroutinefunction(candidate)
    assert minimal_runner._is_coroutine_function(plain_async) is True
    assert minimal_runner._is_coroutine_function(marked_fn) is True
    assert (
        minimal_runner._is_coroutine_function(functools.partial(marked_fn, 1)) is True
    )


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
