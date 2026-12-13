"""Public discovery and JWKS routes that providers fetch to verify assertions."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from tracecat.agent.federation.issuer import (
    ISSUER_PATH_PREFIX,
    get_issuer_url,
    get_published_jwks,
)
from tracecat.agent.federation.keys import SIGNING_ALGORITHM

router = APIRouter(
    prefix=ISSUER_PATH_PREFIX, tags=["oauth-llm-federation"], include_in_schema=False
)


@router.get("/.well-known/openid-configuration")
async def openid_configuration() -> dict[str, Any]:
    """OIDC discovery document for the provider federation issuer."""
    issuer = get_issuer_url()
    return {
        "issuer": issuer,
        "jwks_uri": f"{issuer}/.well-known/jwks.json",
        "response_types_supported": ["id_token"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": [SIGNING_ALGORITHM],
        "claims_supported": ["sub", "aud", "organization_id", "workspace_id"],
    }


@router.get("/.well-known/jwks.json")
async def jwks() -> dict[str, list[dict[str, str]]]:
    """Public key set providers use to verify Tracecat assertions."""
    return {"keys": list(await get_published_jwks())}
