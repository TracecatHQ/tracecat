"""Build the raw FastAPI OpenAPI specification without running a server.

Used at Docker image build time to prebuild ``/app/openapi.json`` so production
API pods can serve ``/openapi.json`` from that base artifact (trimmed/extended
to the deployment's runtime routes at startup) without running FastAPI's full
in-process schema builder.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import meteorjson as orjson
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


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint: ``python -m tracecat.api.openapi_spec [output_path]``."""
    parser = argparse.ArgumentParser(
        description="Generate the raw Tracecat API OpenAPI specification."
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
