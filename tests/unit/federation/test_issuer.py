"""DB-backed unit tests for the LLM federation OIDC issuer and signing keys."""

from __future__ import annotations

import asyncio
import re
import sys
import uuid
from collections.abc import AsyncIterator, Mapping
from pathlib import Path

import httpx
import jwt
import orjson
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from fastapi import FastAPI
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from tests.unit.federation.conftest import ORG_ID, WORKSPACE_ID, decode_assertion
from tracecat import config as tracecat_config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation import issuer, keys
from tracecat.agent.federation.router import router
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import LLMFederationSigningKey
from tracecat.mcp.oidc import signing as mcp_signing
from tracecat.mcp.oidc.config import get_issuer_url as get_mcp_issuer_url

pytestmark = pytest.mark.usefixtures("db")

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEST_KEYRING_V1 = orjson.dumps(
    {"current_key_id": "v1", "keys": {"v1": "a" * 64}}
).decode()
_TEST_KEYRING_V1_V2 = orjson.dumps(
    {"current_key_id": "v2", "keys": {"v1": "a" * 64, "v2": "b" * 64}}
).decode()
_TEST_KEYRING_V2 = orjson.dumps(
    {"current_key_id": "v2", "keys": {"v2": "b" * 64}}
).decode()


async def _reset_signing_keys() -> None:
    async with get_async_session_bypass_rls_context_manager() as db:
        await db.execute(delete(LLMFederationSigningKey))
        await db.commit()
    keys.clear_signing_key_cache()


@pytest.fixture(autouse=True)
async def _cleanup_custom_keyring_rows() -> AsyncIterator[None]:
    yield
    await _reset_signing_keys()


@pytest.mark.anyio
async def test_concurrent_first_boots_create_one_active_key() -> None:
    await _reset_signing_keys()

    first, second = await asyncio.gather(
        keys.get_active_signing_key(),
        keys.get_active_signing_key(),
    )

    assert first.kid == second.kid
    assert first.public_jwk == second.public_jwk

    async with get_async_session_bypass_rls_context_manager() as db:
        count = (
            await db.execute(select(func.count()).select_from(LLMFederationSigningKey))
        ).scalar_one()
    assert count == 1


@pytest.mark.anyio
async def test_rotation_overlap_publishes_staged_and_retiring_and_clears_retired_material() -> (
    None
):
    await _reset_signing_keys()
    initial = await keys.get_active_signing_key()
    pre_rotation_token = await issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience="aud-1"
    )
    assert jwt.get_unverified_header(pre_rotation_token)["kid"] == initial.kid

    # Stage next key: both active and staged appear in the published JWKS.
    async with get_async_session_bypass_rls_context_manager() as db:
        staged = await keys.stage_signing_key(db)
        await db.commit()
    keys.clear_signing_key_cache()

    published_during_stage = await keys.get_published_jwks()
    assert {jwk["kid"] for jwk in published_during_stage} == {initial.kid, staged.kid}
    assert (await keys.get_active_signing_key()).kid == initial.kid

    # Promote staged key: old key moves to retiring (still published), new key signs.
    async with get_async_session_bypass_rls_context_manager() as db:
        promoted = await keys.promote_staged_signing_key(db)
        await db.commit()
    keys.clear_signing_key_cache()

    assert promoted.kid == staged.kid
    published_during_overlap = await keys.get_published_jwks()
    assert {jwk["kid"] for jwk in published_during_overlap} == {initial.kid, staged.kid}

    # Assertions minted before cutover still verify against the published JWKS.
    pre_claims = await decode_assertion(pre_rotation_token, "aud-1")
    assert pre_claims["sub"] == f"organization:{ORG_ID}"

    # New assertions sign with the promoted active key and verify too.
    post_rotation_token = await issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=None, audience="aud-1"
    )
    assert jwt.get_unverified_header(post_rotation_token)["kid"] == promoted.kid
    post_claims = await decode_assertion(post_rotation_token, "aud-1")
    assert post_claims["sub"] == f"organization:{ORG_ID}"

    # Retire the old key: leaves JWKS and clears stored private + public material.
    async with get_async_session_bypass_rls_context_manager() as db:
        retired_kids = await keys.retire_signing_key(db, kid=initial.kid)
        await db.commit()
    keys.clear_signing_key_cache()

    assert retired_kids == [initial.kid]
    published_after_retire = await keys.get_published_jwks()
    assert [jwk["kid"] for jwk in published_after_retire] == [promoted.kid]

    async with get_async_session_bypass_rls_context_manager() as db:
        retired_row = (
            await db.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.kid == initial.kid
                )
            )
        ).scalar_one()
    assert retired_row.status == keys.SigningKeyStatus.RETIRED.value
    assert retired_row.encrypted_private_key is None
    assert retired_row.public_jwk is None
    assert retired_row.integrity_mac is None
    assert retired_row.retired_at is not None


@pytest.mark.anyio
async def test_corrupt_stored_key_does_not_crash_startup_and_fails_signing_loudly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _reset_signing_keys()
    active = await keys.get_active_signing_key()

    async with get_async_session_bypass_rls_context_manager() as db:
        row = (
            await db.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.kid == active.kid
                )
            )
        ).scalar_one()
        row.encrypted_private_key = b"corrupted-ciphertext"
        await db.commit()
    keys.clear_signing_key_cache()

    # Startup warmup logs a clear error instead of crash-looping the API.
    assert await keys.warm_signing_key_on_startup() is False

    # Active signing still fails loudly with a typed error.
    with pytest.raises(FederationSigningKeyError):
        await keys.get_active_signing_key()


@pytest.mark.anyio
async def test_published_jwks_does_not_decrypt_private_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    active = await keys.get_active_signing_key()
    keys.clear_signing_key_cache()

    def _fail_decrypt(*_: object, **__: object) -> object:
        raise AssertionError("JWKS endpoint must not decrypt private keys")

    monkeypatch.setattr(keys, "_decrypt_private_key", _fail_decrypt)
    assert await keys.get_published_jwks() == (active.public_jwk,)


@pytest.mark.anyio
async def test_concurrent_active_key_refreshes_coalesce_to_one_decryption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    active = await keys.get_active_signing_key()
    keys.clear_signing_key_cache()

    decrypt_calls = 0
    real_decrypt = keys._decrypt_private_key

    def _counting_decrypt(
        kid: str,
        public_jwk: Mapping[str, str],
        encrypted_private_key: bytes,
        keyring: keys.FederationWrappingKeyring,
    ) -> RSAPrivateKey:
        nonlocal decrypt_calls
        decrypt_calls += 1
        return real_decrypt(kid, public_jwk, encrypted_private_key, keyring)

    monkeypatch.setattr(keys, "_decrypt_private_key", _counting_decrypt)

    loaded = await asyncio.gather(*(keys.get_active_signing_key() for _ in range(5)))
    assert all(item.kid == active.kid for item in loaded)
    assert decrypt_calls == 1


@pytest.mark.anyio
async def test_rotation_cli_stage_promote_retire_and_help(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    initial = await keys.get_active_signing_key()

    # Help mentions pasted JWKS timing requirement.
    monkeypatch.setattr(sys, "argv", ["keys", "--help"])
    with pytest.raises(SystemExit) as exc_info:
        keys.main()
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "Copy JWKS" in help_text
    assert "stage" in help_text and "promote" in help_text

    await keys._run_cli("status")
    assert f"active    {initial.kid}" in capsys.readouterr().out

    await keys._run_cli("stage")
    staged_line = capsys.readouterr().out.strip()
    assert staged_line.startswith("staged ")
    staged_kid = staged_line.split()[1]
    assert staged_kid != initial.kid

    await keys._run_cli("promote")
    promoted_line = capsys.readouterr().out.strip()
    assert promoted_line == f"active {staged_kid}"

    await keys._run_cli("retire")
    retired_line = capsys.readouterr().out.strip()
    assert retired_line == f"retired {initial.kid}"

    async with get_async_session_bypass_rls_context_manager() as db:
        rows = {
            row.kid: row
            for row in (await db.execute(select(LLMFederationSigningKey)))
            .scalars()
            .all()
        }
    assert rows[staged_kid].status == keys.SigningKeyStatus.ACTIVE.value
    assert rows[initial.kid].status == keys.SigningKeyStatus.RETIRED.value
    assert rows[initial.kid].encrypted_private_key is None
    assert rows[initial.kid].public_jwk is None
    assert rows[initial.kid].integrity_mac is None


@pytest.mark.anyio
@pytest.mark.parametrize("workspace_id", [WORKSPACE_ID, None])
async def test_assertion_subject_and_claims_are_preserved(
    workspace_id: uuid.UUID | None,
) -> None:
    token = await issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=workspace_id, audience="aud-1"
    )

    header = jwt.get_unverified_header(token)
    active = await keys.get_active_signing_key()
    assert header["alg"] == "RS256"
    assert header["kid"] == active.kid

    claims = await decode_assertion(token, "aud-1")
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert claims["organization_id"] == str(ORG_ID)
    assert claims.get("workspace_id") == (workspace_id and str(workspace_id))
    assert claims["exp"] - claims["iat"] == issuer.ASSERTION_LIFETIME_SECONDS


@pytest.mark.anyio
async def test_assertions_have_unique_jti() -> None:
    first = await decode_assertion(
        await issuer.mint_assertion(
            organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience="aud-1"
        ),
        "aud-1",
    )
    second = await decode_assertion(
        await issuer.mint_assertion(
            organization_id=ORG_ID, workspace_id=WORKSPACE_ID, audience="aud-1"
        ),
        "aud-1",
    )
    assert first["jti"] != second["jti"]


@pytest.mark.anyio
async def test_issuer_key_is_independent_of_user_auth_secret_and_mcp_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr("tracecat.mcp.oidc.signing.get_user_auth_secret", lambda: "a")
    mcp_signing.get_signing_key.cache_clear()
    key_before = await keys.get_active_signing_key()
    mcp_kid = mcp_signing.get_public_jwk()["kid"]
    assert key_before.kid != mcp_kid
    assert issuer.get_issuer_url() != get_mcp_issuer_url()

    # Rotating USER_AUTH_SECRET does not change persisted federation signing keys.
    monkeypatch.setattr("tracecat.auth.secrets.get_user_auth_secret", lambda: "b")
    keys.clear_signing_key_cache()
    key_after = await keys.get_active_signing_key()
    assert key_after.kid == key_before.kid
    assert key_after.public_jwk == key_before.public_jwk
    mcp_signing.get_signing_key.cache_clear()


@pytest.mark.anyio
async def test_discovery_and_jwks_routes_publish_rs256_keys() -> None:
    await _reset_signing_keys()
    active = await keys.get_active_signing_key()

    app = FastAPI()
    app.include_router(router)
    keys.clear_signing_key_cache()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        discovery = await client.get(
            "/oauth/llm-federation/.well-known/openid-configuration"
        )
        jwks = await client.get("/oauth/llm-federation/.well-known/jwks.json")

    assert discovery.status_code == 200
    assert discovery.json()["issuer"] == issuer.get_issuer_url()
    assert discovery.json()["jwks_uri"] == (
        f"{issuer.get_issuer_url()}/.well-known/jwks.json"
    )
    assert discovery.json()["id_token_signing_alg_values_supported"] == ["RS256"]
    assert jwks.status_code == 200
    assert jwks.json() == {"keys": [active.public_jwk]}

    rsa_jwk = jwks.json()["keys"][0]
    rsa_pub = RSAAlgorithm.from_jwk(orjson.dumps(rsa_jwk).decode())
    assert isinstance(rsa_pub, RSAPublicKey)
    assertion = await issuer.mint_assertion(
        organization_id=ORG_ID,
        workspace_id=None,
        audience="api://AzureADTokenExchange",
    )
    claims = jwt.decode(
        assertion,
        key=rsa_pub,
        algorithms=["RS256"],
        audience="api://AzureADTokenExchange",
        issuer=issuer.get_issuer_url(),
    )
    assert claims["sub"] == f"organization:{ORG_ID}"


@pytest.mark.anyio
async def test_warm_cache_serves_signing_and_jwks_without_db_or_keygen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    active = await keys.get_active_signing_key()
    assert await keys.get_published_jwks() == (active.public_jwk,)

    def _fail_if_called(*_: object, **__: object) -> object:
        raise AssertionError("warm cache should not query DB or generate keys")

    monkeypatch.setattr(keys, "_generate_rsa_keypair", _fail_if_called)
    monkeypatch.setattr(
        keys, "get_async_session_bypass_rls_context_manager", _fail_if_called
    )

    token = await issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=None, audience="aud-1"
    )
    assert jwt.get_unverified_header(token)["kid"] == active.kid
    assert await keys.get_published_jwks() == (active.public_jwk,)


@pytest.mark.anyio
async def test_dedicated_keyring_isolates_from_db_key_and_supports_rewrap(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1
    )
    initial = await keys.get_active_signing_key()

    async with get_async_session_bypass_rls_context_manager() as db:
        row = (
            await db.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.kid == initial.kid
                )
            )
        ).scalar_one()
    assert row.encrypted_private_key is not None
    assert row.encrypted_private_key.startswith(b"fed1:v1:")
    assert row.integrity_mac is not None
    assert row.integrity_mac.startswith("fedmac1:v1:")

    # Rotating TRACECAT__DB_ENCRYPTION_KEY does not affect federation keys.
    monkeypatch.setattr(
        tracecat_config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid

    # Overlap keyring (v1 + v2 with current=v2) still reads v1 and rewraps to v2.
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1_V2
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid

    await keys._run_cli("rewrap", dry_run=True)
    assert "would rewrap 1" in capsys.readouterr().out

    await keys._run_cli("rewrap")
    assert "rewrapped 1" in capsys.readouterr().out

    # Drop v1 from the keyring: v2 alone decrypts and authenticates the row.
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V2
    )
    keys.clear_signing_key_cache()
    reloaded = await keys.get_active_signing_key()
    assert reloaded.kid == initial.kid
    assert await keys.get_published_jwks() == (initial.public_jwk,)


@pytest.mark.anyio
async def test_attacker_injected_row_is_ignored_and_tampered_active_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1
    )
    active = await keys.get_active_signing_key()

    attacker_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attacker_jwk = keys.build_rsa_public_jwk(attacker_private.public_key())

    # Compromised non-API DB writer inserts an attacker JWK with dummy ciphertext.
    async with get_async_session_bypass_rls_context_manager() as db:
        db.add(
            LLMFederationSigningKey(
                id=uuid.uuid4(),
                kid=attacker_jwk["kid"],
                public_jwk=attacker_jwk,
                encrypted_private_key=b"fed1:v1:attacker-dummy-ciphertext",
                integrity_mac="fedmac1:v1:" + "0" * 64,
                status=keys.SigningKeyStatus.RETIRING.value,
            )
        )
        await db.commit()
    keys.clear_signing_key_cache()

    published = await keys.get_published_jwks()
    assert [jwk["kid"] for jwk in published] == [active.kid]
    assert attacker_jwk["kid"] not in {jwk["kid"] for jwk in published}

    # Mutating a staged row's status directly in SQL invalidates its MAC too.
    async with get_async_session_bypass_rls_context_manager() as db:
        staged = await keys.stage_signing_key(db)
        await db.commit()
    async with get_async_session_bypass_rls_context_manager() as db:
        old_active = (
            await db.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.kid == active.kid
                )
            )
        ).scalar_one()
        staged_row = (
            await db.execute(
                select(LLMFederationSigningKey).where(
                    LLMFederationSigningKey.kid == staged.kid
                )
            )
        ).scalar_one()
        old_active.status = keys.SigningKeyStatus.RETIRING.value
        await db.flush()
        staged_row.status = keys.SigningKeyStatus.ACTIVE.value
        await db.commit()
    keys.clear_signing_key_cache()

    with pytest.raises(FederationSigningKeyError):
        await keys.get_active_signing_key()
    with pytest.raises(FederationSigningKeyError):
        await keys.get_published_jwks()


@pytest.mark.anyio
async def test_db_constraints_enforce_single_staged_and_non_null_published_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1
    )
    async with get_async_session_bypass_rls_context_manager() as db:
        await keys.stage_signing_key(db)
        await db.commit()

    # Partial unique index allows at most one staged row.
    with pytest.raises(IntegrityError):
        async with get_async_session_bypass_rls_context_manager() as db:
            db.add(
                LLMFederationSigningKey(
                    id=uuid.uuid4(),
                    kid=f"dup-staged-{uuid.uuid4().hex}",
                    public_jwk={"kty": "RSA"},
                    encrypted_private_key=b"fed1:v1:abc",
                    integrity_mac="fedmac1:v1:" + "0" * 64,
                    status=keys.SigningKeyStatus.STAGED.value,
                )
            )
            await db.commit()

    # Non-retired rows require public_jwk and integrity_mac.
    with pytest.raises(IntegrityError):
        async with get_async_session_bypass_rls_context_manager() as db:
            db.add(
                LLMFederationSigningKey(
                    id=uuid.uuid4(),
                    kid=f"missing-jwk-{uuid.uuid4().hex}",
                    public_jwk=None,
                    encrypted_private_key=b"fed1:v1:abc",
                    integrity_mac="fedmac1:v1:" + "0" * 64,
                    status=keys.SigningKeyStatus.RETIRING.value,
                )
            )
            await db.commit()


@pytest.mark.anyio
async def test_multi_tenant_requires_keyring_while_single_tenant_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", True)

    assert await keys.warm_signing_key_on_startup() is False
    with pytest.raises(
        FederationSigningKeyError, match="TRACECAT__LLM_FEDERATION_KEYRING"
    ):
        await keys.get_active_signing_key()
    with pytest.raises(
        FederationSigningKeyError, match="TRACECAT__LLM_FEDERATION_KEYRING"
    ):
        await keys.get_published_jwks()

    # Single-tenant self-hosted falls back to DB encryption key with zero setup.
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", False)
    db_key = Fernet.generate_key().decode()
    monkeypatch.setattr(tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", db_key)
    keys.clear_signing_key_cache()

    fallback_key = await keys.get_active_signing_key()
    assert await keys.get_published_jwks() == (fallback_key.public_jwk,)

    # Single-tenant install can migrate to a dedicated keyring cleanly via rewrap.
    migration_keyring = orjson.dumps(
        {
            "current_key_id": "v1",
            "keys": {"v1": "c" * 64, "db-fallback": db_key},
        }
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", migration_keyring
    )
    async with get_async_session_bypass_rls_context_manager() as db:
        rewrapped, current = await keys.rewrap_signing_keys(db)
        await db.commit()
    assert (rewrapped, current) == (1, 0)

    final_keyring = orjson.dumps(
        {"current_key_id": "v1", "keys": {"v1": "c" * 64}}
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", final_keyring
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == fallback_key.kid


def test_llm_federation_keyring_is_wired_only_to_api_deployments() -> None:
    for name in (
        "docker-compose.yml",
        "docker-compose.dev.yml",
        "docker-compose.local.yml",
    ):
        source = (_REPO_ROOT / name).read_text()
        matches = re.findall(
            r"(?ms)^  ([a-z][a-z0-9_-]*):\n(.*?)(?=^  [a-z][a-z0-9_-]*:\n|\Z)",
            source,
        )
        services_with_keyring = [
            svc for svc, body in matches if "TRACECAT__LLM_FEDERATION_KEYRING" in body
        ]
        assert services_with_keyring == ["api"], f"{name}: {services_with_keyring}"

    fargate = _REPO_ROOT / "deployments/fargate"
    for rel in ("variables.tf", "main.tf", "modules/ecs/variables.tf"):
        assert "llm_federation_keyring_arn" in (fargate / rel).read_text(), rel

    secrets_tf = (fargate / "modules/ecs/secrets.tf").read_text()
    assert 'name      = "TRACECAT__LLM_FEDERATION_KEYRING"' in secrets_tf
    assert "local.llm_federation_keyring_secret" in secrets_tf
    # Must never appear in base, worker, litellm, or mcp secret sets.
    for forbidden in (
        "required_tracecat_base_secrets",
        "worker_secrets",
        "agent_worker_secrets",
        "executor_secrets",
        "litellm_secrets",
        "mcp_secrets",
    ):
        block = re.search(rf"{forbidden}\s*=.*?(?=\n\n|\Z)", secrets_tf, re.S)
        assert block is not None and "llm_federation_keyring" not in block.group(0)

    iam_tf = (fargate / "modules/ecs/iam.tf").read_text()
    assert "llm_federation_keyring_access" in iam_tf
    assert "api_execution_llm_federation_keyring" in iam_tf
