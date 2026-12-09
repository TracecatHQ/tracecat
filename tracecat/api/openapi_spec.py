"""Build and verify the raw FastAPI OpenAPI specification without running a server.

Used at Docker image build time to prebuild ``/app/openapi.json`` so production
API pods serve ``/openapi.json`` directly from disk without running FastAPI's
in-process schema builder.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import orjson
from httpx_oauth.oauth2 import BaseOAuth2

_DEFAULT_GENERATION_ENV: dict[str, str] = {
    "TRACECAT__AUTH_TYPES": "basic,oidc",
    "OIDC_ISSUER": "https://issuer.example.com",
    "OIDC_CLIENT_ID": "openapi-client",
    "OIDC_CLIENT_SECRET": "openapi-client-secret",
    "USER_AUTH_SECRET": "openapi-stub-secret",
}


class OpenAPIOpenIDStub(BaseOAuth2[dict[str, str]]):
    """Stub OIDC client used only for offline OpenAPI generation.

    ``httpx_oauth.clients.openid.OpenID`` performs network discovery in
    ``__init__``, which would make build-time schema generation depend on a
    live issuer. For OpenAPI generation we only need route construction to
    succeed without touching the network.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        openid_configuration_endpoint: str,
        name: str = "openid",
        base_scopes: list[str] | None = None,
    ) -> None:
        del openid_configuration_endpoint
        super().__init__(
            client_id,
            client_secret,
            "https://issuer.example.com/oauth/authorize",
            "https://issuer.example.com/oauth/token",
            name=name,
            base_scopes=base_scopes,
        )


def build_openapi_spec() -> dict[str, Any]:
    """Build and return the raw FastAPI OpenAPI schema dict (with path sorting)."""
    # Deferred import: `tracecat.api.app` constructs the app at import time, so
    # the offline OIDC stub must be active first.
    with patch("tracecat.auth.oidc.OpenID", OpenAPIOpenIDStub):
        from tracecat.api.app import app

        return app.openapi()


def write_openapi_spec(output_path: Path) -> bytes:
    """Generate the raw OpenAPI spec and write compact UTF-8 JSON to ``output_path``."""
    spec = build_openapi_spec()
    payload = orjson.dumps(spec)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return payload


def check_openapi_spec(spec_path: Path) -> bool:
    """Verify ``spec_path`` matches the spec generated from the current codebase."""
    try:
        raw = spec_path.read_bytes()
    except OSError as exc:
        print(
            f"OpenAPI spec check failed: cannot read {spec_path}: {exc}",
            file=sys.stderr,
        )
        return False

    try:
        actual = orjson.loads(raw)
    except orjson.JSONDecodeError as exc:
        print(
            f"OpenAPI spec check failed: invalid JSON in {spec_path}: {exc}",
            file=sys.stderr,
        )
        return False

    expected = build_openapi_spec()
    if not isinstance(actual, dict):
        print(
            f"OpenAPI spec check failed: {spec_path} does not contain a JSON object",
            file=sys.stderr,
        )
        return False

    actual_paths = actual.get("paths", {})
    expected_paths = expected.get("paths", {})
    same_path_order = (
        isinstance(actual_paths, dict)
        and isinstance(expected_paths, dict)
        and list(actual_paths.keys()) == list(expected_paths.keys())
    )
    if actual != expected or not same_path_order:
        actual_keys = set(actual_paths) if isinstance(actual_paths, dict) else set()
        expected_keys = (
            set(expected_paths) if isinstance(expected_paths, dict) else set()
        )
        missing = sorted(expected_keys - actual_keys)[:5]
        extra = sorted(actual_keys - expected_keys)[:5]
        print(
            f"OpenAPI spec check failed: {spec_path} does not match current app.openapi() "
            f"(missing_paths={missing}, extra_paths={extra}, same_path_order={same_path_order})",
            file=sys.stderr,
        )
        return False

    return True


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint: generate or ``--check`` the Tracecat API OpenAPI spec."""
    parser = argparse.ArgumentParser(
        description="Generate or verify the raw Tracecat API OpenAPI specification."
    )
    parser.add_argument(
        "--check",
        type=Path,
        metavar="PATH",
        help="Verify that PATH matches the OpenAPI spec built from the current code.",
    )
    parser.add_argument(
        "output_path",
        nargs="?",
        type=Path,
        help="Destination JSON file path (writes to stdout if omitted).",
    )
    args = parser.parse_args(argv)

    # Only populate placeholder auth env inside the offline CLI entrypoint
    # (never mutate os.environ from importable helpers). Preserve an explicitly
    # empty TRACECAT__AUTH_TYPES so runtime default semantics apply.
    missing_defaults = {
        key: value
        for key, value in _DEFAULT_GENERATION_ENV.items()
        if (
            key not in os.environ
            if key == "TRACECAT__AUTH_TYPES"
            else not os.environ.get(key)
        )
    }
    with patch.dict(os.environ, missing_defaults):
        if args.check is not None:
            if args.output_path is not None:
                parser.error("Cannot combine --check with an output_path argument.")
            if not check_openapi_spec(args.check):
                raise SystemExit(1)
            print(f"OpenAPI spec OK: {args.check}", file=sys.stderr)
            return

        if args.output_path is not None:
            payload = write_openapi_spec(args.output_path)
            print(
                f"OpenAPI spec written to {args.output_path} ({len(payload)} bytes)",
                file=sys.stderr,
            )
        else:
            payload = orjson.dumps(build_openapi_spec())
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.write(b"\n")


if __name__ == "__main__":
    main()
