"""DB-backed unit tests for the workload identity OIDC issuer, keyring, and CLI."""

from __future__ import annotations

import asyncio
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from types import SimpleNamespace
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
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.federation.conftest import (
    OPENAI_FEDERATED,
    ORG_ID,
    WORKSPACE_ID,
    decode_assertion,
    gateway_role,
    resolved_credentials,
)
from tracecat import config as tracecat_config
from tracecat.agent.exceptions import FederationSigningKeyError
from tracecat.agent.federation import cli, internal_router, issuer, keyring, keys
from tracecat.agent.federation.router import router
from tracecat.agent.federation.schemas import FEDERATED_CREDENTIALS_PATH
from tracecat.agent.provider.types import ResolvedProviderCredentials
from tracecat.api import app as api_app
from tracecat.auth.dependencies import OrgUserRole, ServiceRole
from tracecat.auth.types import Role
from tracecat.db.engine import (
    get_async_engine,
    get_async_session_bypass_rls_context_manager,
)
from tracecat.db.models import WorkloadIdentitySigningKey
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


async def _commit_with_db[T](fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async with get_async_session_bypass_rls_context_manager() as db:
        result = await fn(db)
        await db.commit()
        return result


async def _reset_signing_keys() -> None:
    await _commit_with_db(lambda db: db.execute(delete(WorkloadIdentitySigningKey)))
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
            await db.execute(
                select(func.count()).select_from(WorkloadIdentitySigningKey)
            )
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

    staged = await _commit_with_db(keys.stage_signing_key)
    keys.clear_signing_key_cache()

    assert staged.kid != initial.kid
    assert (await keys.get_active_signing_key()).kid == initial.kid
    published_after_stage = await keys.get_published_jwks()
    assert [jwk["kid"] for jwk in published_after_stage] == [initial.kid, staged.kid]

    token_before_promote = await issuer.mint_assertion(
        organization_id=ORG_ID, audience="aud-1"
    )
    assert jwt.get_unverified_header(token_before_promote)["kid"] == initial.kid

    promoted = await _commit_with_db(keys.promote_staged_signing_key)
    keys.clear_signing_key_cache()

    assert promoted.kid == staged.kid
    assert (await keys.get_active_signing_key()).kid == promoted.kid
    published_after_promote = await keys.get_published_jwks()
    assert {jwk["kid"] for jwk in published_after_promote} == {
        promoted.kid,
        initial.kid,
    }
    assert published_after_promote[0]["kid"] == promoted.kid

    assert (await decode_assertion(token_before_promote, "aud-1"))["sub"] == (
        f"organization:{ORG_ID}"
    )
    token_after_promote = await issuer.mint_assertion(
        organization_id=ORG_ID, audience="aud-1"
    )
    assert jwt.get_unverified_header(token_after_promote)["kid"] == promoted.kid

    retired_kids = await _commit_with_db(
        lambda db: keys.retire_signing_key(db, kid=initial.kid)
    )
    keys.clear_signing_key_cache()

    assert retired_kids == [initial.kid]
    assert [jwk["kid"] for jwk in await keys.get_published_jwks()] == [promoted.kid]

    async with get_async_session_bypass_rls_context_manager() as db:
        retired_row = (
            await db.execute(
                select(WorkloadIdentitySigningKey).where(
                    WorkloadIdentitySigningKey.kid == initial.kid
                )
            )
        ).scalar_one()
    assert retired_row.status == keys.SigningKeyStatus.RETIRED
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

    async def _corrupt(db: AsyncSession) -> None:
        row = (
            await db.execute(
                select(WorkloadIdentitySigningKey).where(
                    WorkloadIdentitySigningKey.kid == active.kid
                )
            )
        ).scalar_one()
        row.encrypted_private_key = b"corrupted-ciphertext"

    await _commit_with_db(_corrupt)
    keys.clear_signing_key_cache()

    await keys.warm_signing_key_on_startup()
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
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", bad_keyring
    )
    keys.clear_signing_key_cache()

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

    monkeypatch.setattr(tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", raw)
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
    monkeypatch.setattr(tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", True)

    generic_calls = 0

    async def _fail_generic(*_: object, **__: object) -> object:
        nonlocal generic_calls
        generic_calls += 1
        raise AssertionError("generic_exception_handler must not be reached")

    monkeypatch.setattr(api_app, "generic_exception_handler", _fail_generic)

    async def _resolve(
        _session: object, *, provider: str, **_: object
    ) -> ResolvedProviderCredentials:
        return resolved_credentials(provider, OPENAI_FEDERATED)

    @asynccontextmanager
    async def _with_session(**_: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(session=None)

    monkeypatch.setattr(
        internal_router.AgentManagementService, "with_session", _with_session
    )
    monkeypatch.setattr(
        internal_router.resolution, "resolve_provider_credentials", _resolve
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
        jwks_resp = await client.get("/oauth/workload-identity/.well-known/jwks.json")
        setup_resp = await client.get("/agent/providers/openai/workload-identity")
        exchange_resp = await client.post(
            FEDERATED_CREDENTIALS_PATH,
            json={"provider": "openai", "catalog_id": str(uuid.uuid4())},
        )
    # Helm/cloud ingress preserves /api with root_path="/api" on the ASGI scope.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, root_path="/api"), base_url="http://test"
    ) as prefixed_client:
        prefixed_jwks_resp = await prefixed_client.get(
            "/api/oauth/workload-identity/.well-known/jwks.json"
        )

    assert generic_calls == 0
    for resp in (jwks_resp, prefixed_jwks_resp, setup_resp, exchange_resp):
        assert resp.status_code == 503
        assert resp.json()["detail"]["kind"] == "signing_key_unavailable"
    # Unauthenticated JWKS hides internal keyring/config names (with or without /api root_path).
    for resp in (jwks_resp, prefixed_jwks_resp):
        assert (
            "TRACECAT__WORKLOAD_IDENTITY_KEYRING"
            not in resp.json()["detail"]["message"]
        )
        assert (
            resp.json()["detail"]["message"]
            == "Workload identity signing key is unavailable."
        )
    for resp in (setup_resp, exchange_resp):
        assert "TRACECAT__WORKLOAD_IDENTITY_KEYRING" in resp.json()["detail"]["message"]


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
async def test_active_key_refresh_coalesces_and_skips_reparse_when_unchanged(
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
        wrapping_keyring: keyring.FederationWrappingKeyring,
    ) -> RSAPrivateKey:
        nonlocal decrypt_calls
        decrypt_calls += 1
        return real_decrypt(kid, public_jwk, encrypted_private_key, wrapping_keyring)

    monkeypatch.setattr(keys, "_decrypt_private_key", _counting_decrypt)

    # Concurrent cold misses coalesce to a single decryption.
    loaded = await asyncio.gather(*(keys.get_active_signing_key() for _ in range(5)))
    assert all(item.kid == active.kid for item in loaded)
    assert decrypt_calls == 1

    # When the TTL cache expires and the active row is unchanged, skip re-parsing RSA.
    keys.get_active_signing_key.cache_clear()
    reloaded = await keys.get_active_signing_key()
    assert reloaded.kid == active.kid
    assert decrypt_calls == 1


def test_rotation_cli_main_command_outputs_and_help(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1
    )

    async def _seed_initial() -> keys.SigningKey:
        await _reset_signing_keys()
        try:
            return await keys.get_active_signing_key()
        finally:
            await get_async_engine().dispose()

    initial = asyncio.run(_seed_initial())

    try:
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

        monkeypatch.setattr(
            tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1_V2
        )
        assert cli.main(["rewrap", "--dry-run"]) == 0
        assert "would rewrap 1" in capsys.readouterr().out

        assert cli.main(["rewrap"]) == 0
        assert "rewrapped 1" in capsys.readouterr().out
    finally:

        async def _cleanup() -> None:
            try:
                await _reset_signing_keys()
            finally:
                await get_async_engine().dispose()

        asyncio.run(_cleanup())


@pytest.mark.anyio
async def test_assertion_is_org_scoped_and_carries_no_workspace_id_claim() -> None:
    token = await issuer.mint_assertion(organization_id=ORG_ID, audience="aud-1")

    header = jwt.get_unverified_header(token)
    active = await keys.get_active_signing_key()
    assert header["alg"] == "RS256"
    assert header["kid"] == active.kid

    claims = await decode_assertion(token, "aud-1")
    assert claims["sub"] == f"organization:{ORG_ID}"
    assert claims["organization_id"] == str(ORG_ID)
    assert "workspace_id" not in claims


@pytest.mark.anyio
async def test_assertions_have_unique_jti() -> None:
    first = await issuer.mint_assertion(organization_id=ORG_ID, audience="aud-1")
    second = await issuer.mint_assertion(organization_id=ORG_ID, audience="aud-1")

    first_claims = await decode_assertion(first, "aud-1")
    second_claims = await decode_assertion(second, "aud-1")
    assert first_claims["jti"] != second_claims["jti"]


@pytest.mark.anyio
async def test_issuer_key_is_independent_of_user_auth_secret_and_mcp_issuer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr("tracecat.mcp.oidc.signing.get_user_auth_secret", lambda: "a")
    mcp_signing.get_signing_key.cache_clear()
    key_before = await keys.get_active_signing_key()
    assert key_before.kid != mcp_signing.get_public_jwk()["kid"]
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
            "/oauth/workload-identity/.well-known/openid-configuration"
        )
        jwks = await client.get("/oauth/workload-identity/.well-known/jwks.json")

    assert discovery.status_code == 200
    assert discovery.json()["issuer"] == issuer.get_issuer_url()
    assert discovery.json()["jwks_uri"] == (
        f"{issuer.get_issuer_url()}/.well-known/jwks.json"
    )
    assert discovery.json()["id_token_signing_alg_values_supported"] == ["RS256"]
    assert discovery.json()["claims_supported"] == ["sub", "aud", "organization_id"]
    assert jwks.status_code == 200
    assert jwks.headers["cache-control"] == "public, max-age=60"
    assert jwks.json() == {"keys": [active.public_jwk]}

    rsa_jwk = jwks.json()["keys"][0]
    rsa_pub = RSAAlgorithm.from_jwk(orjson.dumps(rsa_jwk).decode())
    assert isinstance(rsa_pub, RSAPublicKey)
    assertion = await issuer.mint_assertion(
        organization_id=ORG_ID,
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

    token = await issuer.mint_assertion(organization_id=ORG_ID, audience="aud-1")
    assert jwt.get_unverified_header(token)["kid"] == active.kid
    assert await keys.get_published_jwks() == (active.public_jwk,)


@pytest.mark.anyio
async def test_dedicated_keyring_isolates_from_db_key_and_supports_rewrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1
    )
    initial = await keys.get_active_signing_key()

    async with get_async_session_bypass_rls_context_manager() as db:
        row = (
            await db.execute(
                select(WorkloadIdentitySigningKey).where(
                    WorkloadIdentitySigningKey.kid == initial.kid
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
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1_V2
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid

    async def _rewrap(db: AsyncSession) -> None:
        assert await keys.rewrap_signing_keys(db, dry_run=True) == (1, 0)
        assert await keys.rewrap_signing_keys(db) == (1, 0)

    await _commit_with_db(_rewrap)

    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V2
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == initial.kid
    assert await keys.get_published_jwks() == (initial.public_jwk,)


@pytest.mark.anyio
async def test_attacker_injected_row_is_ignored_and_tampered_active_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1
    )
    active = await keys.get_active_signing_key()

    attacker_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attacker_jwk = keys.build_rsa_public_jwk(attacker_private.public_key())

    async def _inject_attacker(db: AsyncSession) -> None:
        db.add_all(
            [
                WorkloadIdentitySigningKey(
                    id=uuid.uuid4(),
                    kid=attacker_jwk["kid"],
                    public_jwk=attacker_jwk,
                    encrypted_private_key=b"fed1:v1:attacker-dummy-ciphertext",
                    integrity_mac="fedmac1:v1:" + "0" * 64,
                    status=keys.SigningKeyStatus.RETIRING,
                ),
                WorkloadIdentitySigningKey(
                    id=uuid.uuid4(),
                    kid="non-ascii-mac-row",
                    public_jwk=attacker_jwk,
                    encrypted_private_key=b"fed1:v1:abc",
                    integrity_mac="fedmac1:v1:\u00e9" + "0" * 63,
                    status=keys.SigningKeyStatus.RETIRING,
                ),
                WorkloadIdentitySigningKey(
                    id=uuid.uuid4(),
                    kid="list-jwk-row",
                    public_jwk=["not", "a", "dict"],  # type: ignore[arg-type] -- corrupt JSONB payload
                    encrypted_private_key=b"fed1:v1:abc",
                    integrity_mac="fedmac1:v1:" + "0" * 64,
                    status=keys.SigningKeyStatus.RETIRING,
                ),
            ]
        )

    await _commit_with_db(_inject_attacker)
    keys.clear_signing_key_cache()

    published = await keys.get_published_jwks()
    assert [jwk["kid"] for jwk in published] == [active.kid]

    staged = await _commit_with_db(keys.stage_signing_key)

    async def _tamper_promote(db: AsyncSession) -> None:
        old_active = (
            await db.execute(
                select(WorkloadIdentitySigningKey).where(
                    WorkloadIdentitySigningKey.kid == active.kid
                )
            )
        ).scalar_one()
        staged_row = (
            await db.execute(
                select(WorkloadIdentitySigningKey).where(
                    WorkloadIdentitySigningKey.kid == staged.kid
                )
            )
        ).scalar_one()
        old_active.status = keys.SigningKeyStatus.RETIRING
        await db.flush()
        staged_row.status = keys.SigningKeyStatus.ACTIVE

    await _commit_with_db(_tamper_promote)
    keys.clear_signing_key_cache()

    with pytest.raises(FederationSigningKeyError):
        await keys.get_active_signing_key()
    with pytest.raises(FederationSigningKeyError):
        await keys.get_published_jwks()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("bad_public_jwk", "bad_mac"),
    [
        ({"kty": "RSA", "kid": "x"}, "fedmac1:v1:\u00e9" + "0" * 63),
        (["not-a-mapping"], "fedmac1:v1:" + "0" * 64),
        ("not-a-mapping", "fedmac1:v1:" + "0" * 64),
    ],
)
async def test_startup_survives_malformed_active_row_mac_or_jwk_shape(
    monkeypatch: pytest.MonkeyPatch,
    bad_public_jwk: object,
    bad_mac: str,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1
    )

    async def _seed_malformed_active(db: AsyncSession) -> None:
        db.add(
            WorkloadIdentitySigningKey(
                id=uuid.uuid4(),
                kid=f"malformed-{uuid.uuid4().hex}",
                public_jwk=bad_public_jwk,  # type: ignore[arg-type] -- corrupt JSONB payload
                encrypted_private_key=b"fed1:v1:abc",
                integrity_mac=bad_mac,
                status=keys.SigningKeyStatus.ACTIVE,
            )
        )

    await _commit_with_db(_seed_malformed_active)
    keys.clear_signing_key_cache()

    # Must not raise TypeError/ValueError or crash API startup.
    await keys.warm_signing_key_on_startup()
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
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", _TEST_KEYRING_V1
    )
    await _commit_with_db(keys.stage_signing_key)

    async def _add_row(
        db: AsyncSession, *, public_jwk: dict[str, str] | None, status: str
    ) -> None:
        db.add(
            WorkloadIdentitySigningKey(
                id=uuid.uuid4(),
                kid=f"bad-{uuid.uuid4().hex}",
                public_jwk=public_jwk,
                encrypted_private_key=b"fed1:v1:abc",
                integrity_mac="fedmac1:v1:" + "0" * 64,
                status=status,
            )
        )

    with pytest.raises(IntegrityError):
        await _commit_with_db(
            lambda db: _add_row(
                db, public_jwk={"kty": "RSA"}, status=keys.SigningKeyStatus.STAGED
            )
        )
    with pytest.raises(IntegrityError):
        await _commit_with_db(
            lambda db: _add_row(
                db, public_jwk=None, status=keys.SigningKeyStatus.RETIRING
            )
        )


@pytest.mark.anyio
async def test_multi_tenant_requires_keyring_and_fallback_migration_requires_key_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _reset_signing_keys()
    monkeypatch.setattr(tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__EE_MULTI_TENANT", True)

    await keys.warm_signing_key_on_startup()
    with pytest.raises(
        FederationSigningKeyError, match="TRACECAT__WORKLOAD_IDENTITY_KEYRING"
    ):
        await keys.get_active_signing_key()
    with pytest.raises(
        FederationSigningKeyError, match="TRACECAT__WORKLOAD_IDENTITY_KEYRING"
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
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", migration_keyring
    )
    startup_errors: list[str] = []
    monkeypatch.setattr(
        keys.logger, "error", lambda msg, **_: startup_errors.append(msg)
    )
    keys.clear_signing_key_cache()
    await keys.warm_signing_key_on_startup()
    assert any("db-fallback" in msg for msg in startup_errors)
    with pytest.raises(FederationSigningKeyError, match="db-fallback"):
        await _commit_with_db(keys.rewrap_signing_keys)

    # Rotating via stage -> promote -> retire replaces the RSA key under v1 cleanly.
    staged = await _commit_with_db(keys.stage_signing_key)
    promoted = await _commit_with_db(keys.promote_staged_signing_key)
    retired = await _commit_with_db(keys.retire_signing_key)
    assert promoted.kid == staged.kid and promoted.kid != fallback_key.kid
    assert retired == [fallback_key.kid]

    final_keyring = orjson.dumps(
        {"current_key_id": "v1", "keys": {"v1": "c" * 64}}
    ).decode()
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__WORKLOAD_IDENTITY_KEYRING", final_keyring
    )
    keys.clear_signing_key_cache()
    assert (await keys.get_active_signing_key()).kid == promoted.kid
