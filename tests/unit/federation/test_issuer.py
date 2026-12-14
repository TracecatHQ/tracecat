"""DB-backed unit tests for the LLM federation OIDC issuer, keyring, and CLI."""

from __future__ import annotations

import asyncio
import traceback
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import get_args

import httpx
import jwt
import orjson
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from fastapi import FastAPI
from jwt.algorithms import RSAAlgorithm
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from tests.unit.federation.conftest import (
    OPENAI_FEDERATED,
    ORG_ID,
    WORKSPACE_ID,
    decode_assertion,
    gateway_role,
)
from tracecat import config as tracecat_config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation import cli, internal_router, issuer, keyring, keys
from tracecat.agent.federation.router import router
from tracecat.agent.federation.schemas import FEDERATED_CREDENTIALS_PATH
from tracecat.api import app as api_app
from tracecat.auth.dependencies import OrgUserRole, ServiceRole
from tracecat.auth.types import Role
from tracecat.db.engine import (
    get_async_engine,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.models import LLMFederationSigningKey
from tracecat.mcp.oidc import signing as mcp_signing
from tracecat.mcp.oidc.config import get_issuer_url as get_mcp_issuer_url

pytestmark = pytest.mark.usefixtures("db")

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
async def _cleanup_signing_keys() -> AsyncIterator[None]:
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
async def test_silent_key_regeneration_logs_error_with_new_kid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    error_logs: list[tuple[str, dict[str, object]]] = []

    def _capture_error(message: str, **kwargs: object) -> None:
        error_logs.append((message, kwargs))

    monkeypatch.setattr(keys.logger, "error", _capture_error)
    regenerated = await keys.get_active_signing_key()

    assert any(
        "generated new active signing key" in msg and kw.get("kid") == regenerated.kid
        for msg, kw in error_logs
    )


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

    async with get_async_session_bypass_rls_context_manager() as db:
        staged = await keys.stage_signing_key(db)
        await db.commit()
    keys.clear_signing_key_cache()

    published_during_stage = await keys.get_published_jwks()
    assert {jwk["kid"] for jwk in published_during_stage} == {initial.kid, staged.kid}
    assert (await keys.get_active_signing_key()).kid == initial.kid

    async with get_async_session_bypass_rls_context_manager() as db:
        promoted = await keys.promote_staged_signing_key(db)
        await db.commit()
    keys.clear_signing_key_cache()

    assert promoted.kid == staged.kid
    published_during_overlap = await keys.get_published_jwks()
    assert {jwk["kid"] for jwk in published_during_overlap} == {initial.kid, staged.kid}

    pre_claims = await decode_assertion(pre_rotation_token, "aud-1")
    assert pre_claims["sub"] == f"organization:{ORG_ID}"

    post_rotation_token = await issuer.mint_assertion(
        organization_id=ORG_ID, workspace_id=None, audience="aud-1"
    )
    assert jwt.get_unverified_header(post_rotation_token)["kid"] == promoted.kid
    post_claims = await decode_assertion(post_rotation_token, "aud-1")
    assert post_claims["sub"] == f"organization:{ORG_ID}"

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
async def test_corrupt_stored_key_does_not_crash_startup_and_fails_signing_loudly() -> (
    None
):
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
    await keys.warm_signing_key_on_startup()

    # Active signing still fails loudly with a typed error.
    with pytest.raises(FederationSigningKeyError):
        await keys.get_active_signing_key()


@pytest.mark.anyio
@pytest.mark.parametrize("bad_key_id", ["k" * 56, "v1-\u00e9", "bad:id", "bad id"])
async def test_keyring_rejects_oversized_and_non_ascii_key_ids_without_crashing_startup(
    monkeypatch: pytest.MonkeyPatch,
    bad_key_id: str,
) -> None:
    bad_keyring = orjson.dumps(
        {"current_key_id": bad_key_id, "keys": {bad_key_id: "a" * 64}}
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", bad_keyring
    )
    keys.clear_signing_key_cache()

    # Must raise the typed error (not UnicodeEncodeError or DB truncation) and
    # must never crash API startup.
    await keys.warm_signing_key_on_startup()
    with pytest.raises(FederationSigningKeyError):
        keyring.resolve_wrapping_keyring()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "raw_template",
    [
        '{{"current_key_id": "v1", "keys": {{"v1": "{secret}"',
        '{{"current_key_id": "missing", "keys": {{"v1": "{secret}"}}}}',
        '{{"current_key_id": "v1", "keys": {{"bad:id": "{secret}"}}}}',
    ],
)
async def test_invalid_keyring_error_and_startup_log_never_leak_root_secret(
    monkeypatch: pytest.MonkeyPatch,
    raw_template: str,
) -> None:
    canary = "synthetic-wrapping-root-secret-canary-value"
    raw = raw_template.format(secret=canary)

    with pytest.raises(ValidationError) as val_exc:
        keyring.FederationWrappingKeyring.model_validate_json(raw)
    assert canary not in str(val_exc.value)

    monkeypatch.setattr(tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", raw)
    keys.clear_signing_key_cache()

    with pytest.raises(FederationSigningKeyError) as key_exc:
        keyring.resolve_wrapping_keyring()
    assert key_exc.value.__cause__ is None
    assert key_exc.value.__context__ is None
    assert canary not in "".join(traceback.format_exception(key_exc.value))

    logged_tracebacks: list[str] = []

    def _capture_exception(message: str, **_: object) -> None:
        logged_tracebacks.append(f"{message}\n{traceback.format_exc()}")

    monkeypatch.setattr(keys.logger, "exception", _capture_exception)
    await keys.warm_signing_key_on_startup()
    assert len(logged_tracebacks) == 1
    assert canary not in logged_tracebacks[0]


@pytest.mark.anyio
async def test_federation_routes_return_typed_503_without_hitting_generic_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", True)

    generic_calls = 0

    async def _fail_generic(*_: object, **__: object) -> object:
        nonlocal generic_calls
        generic_calls += 1
        raise AssertionError("generic_exception_handler must not be reached")

    monkeypatch.setattr(api_app, "generic_exception_handler", _fail_generic)

    class _CatalogService:
        async def get_catalog_credentials(
            self, _: uuid.UUID, *, expected_provider: str | None = None
        ) -> dict[str, str]:
            return dict(OPENAI_FEDERATED)

    @asynccontextmanager
    async def _with_session(**_: object) -> AsyncIterator[_CatalogService]:
        yield _CatalogService()

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", _with_session
    )

    app = api_app.create_app()
    org_user = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=ORG_ID,
        workspace_id=WORKSPACE_ID,
        service_id="tracecat-api",
        scopes=frozenset({"agent:read"}),
    )
    app.dependency_overrides[get_args(OrgUserRole)[1].dependency] = lambda: org_user
    app.dependency_overrides[get_args(ServiceRole)[1].dependency] = gateway_role

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        jwks_resp = await client.get("/oauth/llm-federation/.well-known/jwks.json")
        setup_resp = await client.get("/agent/providers/openai/workload-identity")
        exchange_resp = await client.post(
            FEDERATED_CREDENTIALS_PATH,
            json={"provider": "openai", "catalog_id": str(uuid.uuid4())},
        )

    assert generic_calls == 0
    for resp in (jwks_resp, setup_resp, exchange_resp):
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["kind"] == "signing_key_unavailable"
        assert "TRACECAT__LLM_FEDERATION_KEYRING" in detail["message"]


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
        active_keyring: keyring.FederationWrappingKeyring,
    ) -> RSAPrivateKey:
        nonlocal decrypt_calls
        decrypt_calls += 1
        return real_decrypt(kid, public_jwk, encrypted_private_key, active_keyring)

    monkeypatch.setattr(keys, "_decrypt_private_key", _counting_decrypt)

    loaded = await asyncio.gather(*(keys.get_active_signing_key() for _ in range(5)))
    assert all(item.kid == active.kid for item in loaded)
    assert decrypt_calls == 1


def test_rotation_cli_main_stage_promote_retire_rewrap_and_help(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1
    )

    async def _seed_initial() -> keys.SigningKey:
        await _reset_signing_keys()
        try:
            return await keys.get_active_signing_key()
        finally:
            await get_async_engine().dispose()

    initial = asyncio.run(_seed_initial())

    # Help mentions pasted JWKS timing requirement.
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "Copy JWKS" in help_text
    assert "stage" in help_text and "promote" in help_text

    assert cli.main(["status"]) == 0
    assert f"active    {initial.kid}" in capsys.readouterr().out

    assert cli.main(["stage"]) == 0
    staged_line = capsys.readouterr().out.strip()
    assert staged_line.startswith("staged ")
    staged_kid = staged_line.split()[1]
    assert staged_kid != initial.kid

    assert cli.main(["promote"]) == 0
    assert capsys.readouterr().out.strip() == f"active {staged_kid}"

    assert cli.main(["retire"]) == 0
    assert capsys.readouterr().out.strip() == f"retired {initial.kid}"

    # Rewrap CLI transitions keys from v1 -> v2 cleanly.
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1_V2
    )
    assert cli.main(["rewrap", "--dry-run"]) == 0
    assert "would rewrap 1" in capsys.readouterr().out

    assert cli.main(["rewrap"]) == 0
    assert "rewrapped 1" in capsys.readouterr().out

    async def _inspect_and_cleanup() -> dict[str, tuple[str, bool, bool, bool]]:
        try:
            async with get_async_session_bypass_rls_context_manager() as db:
                rows = (
                    (await db.execute(select(LLMFederationSigningKey))).scalars().all()
                )
                result = {
                    row.kid: (
                        row.status,
                        row.encrypted_private_key is not None,
                        row.public_jwk is not None,
                        row.integrity_mac is not None,
                    )
                    for row in rows
                }
            await _reset_signing_keys()
            return result
        finally:
            await get_async_engine().dispose()

    state = asyncio.run(_inspect_and_cleanup())
    assert state[staged_kid] == (keys.SigningKeyStatus.ACTIVE.value, True, True, True)
    assert state[initial.kid] == (
        keys.SigningKeyStatus.RETIRED.value,
        False,
        False,
        False,
    )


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

    monkeypatch.setattr(
        tracecat_config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid

    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", _TEST_KEYRING_V1_V2
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid

    async with get_async_session_bypass_rls_context_manager() as db:
        assert await keys.rewrap_signing_keys(db, dry_run=True) == (1, 0)
        assert await keys.rewrap_signing_keys(db) == (1, 0)
        await db.commit()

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
async def test_multi_tenant_requires_keyring_and_fallback_migration_requires_key_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", True)

    await keys.warm_signing_key_on_startup()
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

    # Rewrap refuses db-fallback rows so the shared RSA key is rotated, not reused.
    migration_keyring = orjson.dumps(
        {
            "current_key_id": "v1",
            "keys": {"v1": "c" * 64, "db-fallback": db_key},
        }
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", migration_keyring
    )
    with pytest.raises(FederationSigningKeyError, match="db-fallback"):
        async with get_async_session_bypass_rls_context_manager() as db:
            await keys.rewrap_signing_keys(db)

    # Rotating via stage -> promote -> retire replaces the RSA key under v1 cleanly.
    async with get_async_session_bypass_rls_context_manager() as db:
        staged = await keys.stage_signing_key(db)
        await db.commit()
    async with get_async_session_bypass_rls_context_manager() as db:
        promoted = await keys.promote_staged_signing_key(db)
        await db.commit()
    async with get_async_session_bypass_rls_context_manager() as db:
        retired = await keys.retire_signing_key(db)
        await db.commit()
    assert promoted.kid == staged.kid and promoted.kid != fallback_key.kid
    assert retired == [fallback_key.kid]

    final_keyring = orjson.dumps(
        {"current_key_id": "v1", "keys": {"v1": "c" * 64}}
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__LLM_FEDERATION_KEYRING", final_keyring
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == promoted.kid
