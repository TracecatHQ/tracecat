"""Unit tests for the LLM federation OIDC issuer and signing keys."""

from __future__ import annotations

import uuid

import jwt
import orjson
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from tests.unit.federation.conftest import ORG_ID, WORKSPACE_ID, decode_assertion
from tracecat.agent.federation import issuer
from tracecat.agent.federation.router import router
from tracecat.auth.signing_keys import SigningAlgorithm, clear_signing_key_caches
from tracecat.mcp.oidc import signing as mcp_signing
from tracecat.mcp.oidc.config import get_issuer_url as get_mcp_issuer_url


@pytest.mark.parametrize("workspace_id", [WORKSPACE_ID, None])
def test_assertion_subject_is_the_org(workspace_id: uuid.UUID | None) -> None:
    token = issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=workspace_id, audience="aud-1"
    )

    claims = decode_assertion(token, "aud-1")
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert claims["organization_id"] == str(ORG_ID)
    assert claims.get("workspace_id") == (workspace_id and str(workspace_id))
    assert claims["exp"] - claims["iat"] == issuer.ASSERTION_LIFETIME_SECONDS
    assert (
        jwt.get_unverified_header(token)["kid"]
        == issuer.get_signing_key().public_jwk["kid"]
    )


def test_assertions_have_unique_jti() -> None:
    first = decode_assertion(
        issuer.mint_assertion(
            organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience="aud-1"
        ),
        "aud-1",
    )
    second = decode_assertion(
        issuer.mint_assertion(
            organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience="aud-1"
        ),
        "aud-1",
    )
    assert first["jti"] != second["jti"]


def test_issuer_key_is_separate_from_mcp_issuer() -> None:
    assert (
        issuer.get_signing_key().public_jwk["kid"]
        != mcp_signing.get_public_jwk()["kid"]
    )
    assert issuer.get_issuer_url() != get_mcp_issuer_url()


def test_discovery_and_jwks_routes_publish_es256_and_rs256() -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    discovery = client.get("/oauth/llm-federation/.well-known/openid-configuration")
    jwks = client.get("/oauth/llm-federation/.well-known/jwks.json")

    assert discovery.status_code == 200
    assert discovery.json()["issuer"] == issuer.get_issuer_url()
    assert discovery.json()["jwks_uri"] == (
        f"{issuer.get_issuer_url()}/.well-known/jwks.json"
    )
    assert discovery.json()["id_token_signing_alg_values_supported"] == [
        "ES256",
        "RS256",
    ]
    assert jwks.json() == {
        "keys": [key.public_jwk for key in issuer.get_signing_keys()]
    }

    rsa_jwk = next(key for key in jwks.json()["keys"] if key["alg"] == "RS256")
    rsa_pub = RSAAlgorithm.from_jwk(orjson.dumps(rsa_jwk).decode())
    assert isinstance(rsa_pub, RSAPublicKey)
    assertion = issuer.mint_assertion(
        organization_id=ORG_ID,
        workspace_id=None,
        audience="api://AzureADTokenExchange",
        algorithm="RS256",
    )
    claims = jwt.decode(
        assertion,
        key=rsa_pub,
        algorithms=["RS256"],
        audience="api://AzureADTokenExchange",
        issuer=issuer.get_issuer_url(),
    )
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.parametrize("algorithm", ["ES256", "RS256"])
def test_signing_key_cache_tracks_secret_consistently(
    monkeypatch: pytest.MonkeyPatch, algorithm: SigningAlgorithm
) -> None:
    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "secret-a"
    )
    key_a = issuer.get_signing_key(algorithm)

    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "secret-b"
    )
    key_b = issuer.get_signing_key(algorithm)

    assert key_a.public_jwk["kid"] != key_b.public_jwk["kid"]
    clear_signing_key_caches()
    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "secret-a"
    )
    assert issuer.get_signing_key(algorithm).public_jwk == key_a.public_jwk
