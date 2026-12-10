"""Unit tests for TRACECAT__SERVICE_PREVIOUS_KEYS and service key rotation."""

from __future__ import annotations

import importlib
import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import jwt
import pytest
from fastapi import HTTPException

from tracecat import config
from tracecat.agent.channels.types import ChannelIdentity
from tracecat.agent.channels.users import tokens as channel_user_tokens
from tracecat.agent.channels.users.tokens import (
    ChannelLinkInvalid,
    mint_link_token,
    mint_sign_in_state,
    read_link_token,
    read_sign_in_state,
)
from tracecat.agent.tokens import (
    mint_agent_otel_token,
    mint_llm_token,
    mint_mcp_token,
    verify_agent_otel_token,
    verify_llm_token,
    verify_mcp_token,
)
from tracecat.auth import secrets as auth_secrets
from tracecat.auth.credentials import _authenticate_service
from tracecat.auth.executor_tokens import mint_executor_token, verify_executor_token
from tracecat.auth.secrets import (
    decode_service_jwt,
    get_service_key,
    get_service_keys,
    verify_service_key,
)
from tracecat.auth.types import Role
from tracecat.clients import AuthenticatedServiceClient
from tracecat.registry.lock.types import RegistryLock

PRIMARY_KEY = "0" * 64
PREVIOUS_KEY = "1" * 64
OLDER_KEY = "2" * 64
WRONG_KEY = "9" * 64


def _registry_lock() -> RegistryLock:
    return RegistryLock(
        origins={"tracecat_registry": "test-version"},
        actions={"core.http_request": "tracecat_registry"},
    )


def _set_keys(
    monkeypatch: pytest.MonkeyPatch,
    *,
    primary: str | None = PRIMARY_KEY,
    previous: tuple[str, ...] = (PREVIOUS_KEY,),
) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", primary)
    monkeypatch.setattr(config, "TRACECAT__SERVICE_PREVIOUS_KEYS", previous)


class TestConfigParsing:
    @pytest.fixture
    def env(self) -> Iterator[pytest.MonkeyPatch]:
        """Undo env changes and restore config attributes after a reload."""
        saved = dict(config.__dict__)
        try:
            with pytest.MonkeyPatch.context() as mp:
                yield mp
        finally:
            config.__dict__.clear()
            config.__dict__.update(saved)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, ()),
            ("", ()),
            (" ,  , ", ()),
            (f" {PREVIOUS_KEY} , , {OLDER_KEY} , ", (PREVIOUS_KEY, OLDER_KEY)),
            (
                f"{PRIMARY_KEY}, {PREVIOUS_KEY}, {PREVIOUS_KEY}, {OLDER_KEY}",
                (PREVIOUS_KEY, OLDER_KEY),
            ),
        ],
    )
    def test_parses_service_previous_keys(
        self,
        env: pytest.MonkeyPatch,
        raw: str | None,
        expected: tuple[str, ...],
    ) -> None:
        env.setenv("TRACECAT__SERVICE_KEY", PRIMARY_KEY)
        if raw is None:
            env.delenv("TRACECAT__SERVICE_PREVIOUS_KEYS", raising=False)
        else:
            env.setenv("TRACECAT__SERVICE_PREVIOUS_KEYS", raw)

        assert importlib.reload(config).TRACECAT__SERVICE_PREVIOUS_KEYS == expected

    def test_rejects_too_many_previous_keys_without_echoing_secrets(
        self, env: pytest.MonkeyPatch
    ) -> None:
        keys = [f"{idx:064x}" for idx in range(1, config.MAX_SERVICE_PREVIOUS_KEYS + 2)]
        env.setenv("TRACECAT__SERVICE_KEY", PRIMARY_KEY)
        env.setenv("TRACECAT__SERVICE_PREVIOUS_KEYS", ",".join(keys))

        with pytest.raises(ValueError, match="at most") as exc_info:
            importlib.reload(config)
        message = str(exc_info.value)
        for key in keys:
            assert key not in message


class TestServiceKeyAccessors:
    def test_get_service_keys_orders_primary_first_and_filters_blanks_and_dupes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(
            monkeypatch,
            primary=PRIMARY_KEY,
            previous=(
                "",
                "   ",
                PRIMARY_KEY,
                f" {PREVIOUS_KEY} ",
                PREVIOUS_KEY,
                OLDER_KEY,
            ),
        )

        assert get_service_key() == PRIMARY_KEY
        assert get_service_keys() == (PRIMARY_KEY, PREVIOUS_KEY, OLDER_KEY)

    def test_get_service_keys_requires_primary_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=None, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="TRACECAT__SERVICE_KEY is not set"):
            get_service_keys()

    @pytest.mark.parametrize(
        ("candidate", "expected"),
        [
            (PRIMARY_KEY, True),
            (PREVIOUS_KEY, True),
            (OLDER_KEY, True),
            (WRONG_KEY, False),
            ("non-ascii-\u00e9", False),
        ],
    )
    def test_verify_service_key_compares_every_key_without_early_exit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        candidate: str,
        expected: bool,
    ) -> None:
        _set_keys(
            monkeypatch,
            primary=PRIMARY_KEY,
            previous=(PREVIOUS_KEY, OLDER_KEY),
        )
        comparisons: list[tuple[bytes, bytes]] = []
        real_compare_digest = secrets.compare_digest

        def spy_compare_digest(a: bytes, b: bytes) -> bool:
            comparisons.append((a, b))
            return real_compare_digest(a, b)

        monkeypatch.setattr(secrets, "compare_digest", spy_compare_digest)

        assert verify_service_key(candidate) is expected
        assert len(comparisons) == 3
        assert [key_bytes for _, key_bytes in comparisons] == [
            PRIMARY_KEY.encode("utf-8"),
            PREVIOUS_KEY.encode("utf-8"),
            OLDER_KEY.encode("utf-8"),
        ]

    def test_verify_service_key_warns_only_when_previous_key_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        warnings: list[tuple[tuple[object, ...], dict[str, object]]] = []
        counter_adds: list[tuple[int, dict[str, str]]] = []
        monkeypatch.setattr(
            auth_secrets.logger,
            "warning",
            lambda *args, **kwargs: warnings.append((args, kwargs)),
        )
        monkeypatch.setattr(
            auth_secrets._PREVIOUS_SERVICE_KEY_VERIFICATIONS,
            "add",
            lambda amount, attrs: counter_adds.append((amount, attrs)),
        )

        assert verify_service_key(PRIMARY_KEY) is True
        assert verify_service_key(WRONG_KEY) is False
        assert warnings == []
        assert counter_adds == []

        assert verify_service_key(PREVIOUS_KEY) is True
        assert len(warnings) == 1
        assert counter_adds == [(1, {"surface": "header"})]
        logged = repr(warnings[0])
        assert PREVIOUS_KEY not in logged
        assert PRIMARY_KEY not in logged


class TestDecodeServiceJwt:
    @staticmethod
    def _encode(
        key: str,
        *,
        aud: str = "test-aud",
        iss: str = "test-iss",
        exp_offset_seconds: int = 60,
    ) -> str:
        now = datetime.now(UTC)
        payload = {
            "iss": iss,
            "aud": aud,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=exp_offset_seconds)).timestamp()),
            "sub": "test-sub",
        }
        return jwt.encode(payload, key, algorithm="HS256")

    def test_accepts_primary_and_previous_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY, OLDER_KEY))

        for signing_key in (PRIMARY_KEY, PREVIOUS_KEY, OLDER_KEY):
            token = self._encode(signing_key)
            decoded = decode_service_jwt(
                token,
                audience="test-aud",
                issuer="test-iss",
                required_claims=("iss", "aud", "iat", "exp", "sub"),
            )
            assert decoded["sub"] == "test-sub"

    @pytest.mark.parametrize(
        ("token_factory", "expected_error"),
        [
            pytest.param(
                lambda: TestDecodeServiceJwt._encode(
                    PRIMARY_KEY, exp_offset_seconds=-10
                ),
                jwt.ExpiredSignatureError,
                id="expired-primary",
            ),
            pytest.param(
                lambda: TestDecodeServiceJwt._encode(PRIMARY_KEY, aud="other-aud"),
                jwt.InvalidAudienceError,
                id="bad-audience",
            ),
            pytest.param(
                lambda: TestDecodeServiceJwt._encode(PRIMARY_KEY, iss="other-iss"),
                jwt.InvalidIssuerError,
                id="bad-issuer",
            ),
            pytest.param(
                lambda: "not-a-jwt",
                jwt.DecodeError,
                id="malformed",
            ),
            pytest.param(
                lambda: jwt.encode(
                    {"iss": "test-iss", "aud": "test-aud"},
                    "",
                    algorithm="none",
                ),
                jwt.InvalidAlgorithmError,
                id="alg-none",
            ),
        ],
    )
    def test_non_signature_errors_fail_on_first_key_without_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        token_factory,
        expected_error: type[Exception],
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY, OLDER_KEY))
        calls = 0
        real_decode = jwt.decode

        def spy_decode(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_decode(*args, **kwargs)

        monkeypatch.setattr(jwt, "decode", spy_decode)

        with pytest.raises(expected_error):
            decode_service_jwt(
                token_factory(),
                audience="test-aud",
                issuer="test-iss",
                required_claims=("iss", "aud", "iat", "exp", "sub"),
            )

        assert calls == 1

    def test_expired_token_signed_with_previous_key_preserves_expiry_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY, OLDER_KEY))
        calls = 0
        real_decode = jwt.decode

        def spy_decode(*args, **kwargs):
            nonlocal calls
            calls += 1
            return real_decode(*args, **kwargs)

        monkeypatch.setattr(jwt, "decode", spy_decode)
        token = self._encode(PREVIOUS_KEY, exp_offset_seconds=-10)

        with pytest.raises(jwt.ExpiredSignatureError):
            decode_service_jwt(
                token,
                audience="test-aud",
                issuer="test-iss",
                required_claims=("iss", "aud", "iat", "exp", "sub"),
            )

        # Failed signature on primary, matched signature on previous, stopped before older.
        assert calls == 2

    def test_wrong_key_raises_invalid_signature_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        token = self._encode(WRONG_KEY)

        with pytest.raises(jwt.InvalidSignatureError):
            decode_service_jwt(
                token,
                audience="test-aud",
                issuer="test-iss",
                required_claims=("iss", "aud", "iat", "exp", "sub"),
            )

    def test_decode_service_jwt_warns_only_when_previous_key_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        warnings: list[tuple[tuple[object, ...], dict[str, object]]] = []
        counter_adds: list[tuple[int, dict[str, str]]] = []
        monkeypatch.setattr(
            auth_secrets.logger,
            "warning",
            lambda *args, **kwargs: warnings.append((args, kwargs)),
        )
        monkeypatch.setattr(
            auth_secrets._PREVIOUS_SERVICE_KEY_VERIFICATIONS,
            "add",
            lambda amount, attrs: counter_adds.append((amount, attrs)),
        )

        decode_service_jwt(
            self._encode(PRIMARY_KEY),
            audience="test-aud",
            issuer="test-iss",
            required_claims=("iss", "aud", "iat", "exp", "sub"),
        )
        with pytest.raises(jwt.InvalidSignatureError):
            decode_service_jwt(
                self._encode(WRONG_KEY),
                audience="test-aud",
                issuer="test-iss",
                required_claims=("iss", "aud", "iat", "exp", "sub"),
            )
        assert warnings == []
        assert counter_adds == []

        decode_service_jwt(
            self._encode(PREVIOUS_KEY),
            audience="test-aud",
            issuer="test-iss",
            required_claims=("iss", "aud", "iat", "exp", "sub"),
        )
        assert len(warnings) == 1
        assert counter_adds == [
            (1, {"surface": "jwt", "audience": "test-aud", "issuer": "test-iss"})
        ]
        logged = repr(warnings[0])
        assert PREVIOUS_KEY not in logged
        assert PRIMARY_KEY not in logged


class TestServiceHeaderAuth:
    @pytest.mark.anyio
    @pytest.mark.parametrize("presented_key", [PRIMARY_KEY, PREVIOUS_KEY])
    async def test_authenticate_service_accepts_primary_and_previous_keys(
        self, monkeypatch: pytest.MonkeyPatch, presented_key: str
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        monkeypatch.setattr(
            config, "TRACECAT__SERVICE_ROLES_WHITELIST", ["tracecat-runner"]
        )
        request = MagicMock()
        request.headers = {
            "x-tracecat-role-service-id": "tracecat-runner",
            "x-tracecat-role-organization-id": str(uuid.uuid4()),
        }

        role = await _authenticate_service(request, api_key=presented_key)

        assert role is not None
        assert role.type == "service"
        assert role.service_id == "tracecat-runner"

    @pytest.mark.anyio
    async def test_authenticate_service_rejects_wrong_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        monkeypatch.setattr(
            config, "TRACECAT__SERVICE_ROLES_WHITELIST", ["tracecat-runner"]
        )
        request = MagicMock()
        request.headers = {"x-tracecat-role-service-id": "tracecat-runner"}

        with pytest.raises(HTTPException) as exc_info:
            await _authenticate_service(request, api_key=WRONG_KEY)

        assert exc_info.value.status_code == 401

    @pytest.mark.anyio
    async def test_outbound_service_client_uses_primary_key_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        role = Role(type="service", service_id="tracecat-runner")

        async with AuthenticatedServiceClient(role=role) as client:
            assert client.headers["x-tracecat-service-key"] == PRIMARY_KEY


class TestExecutorTokenRotation:
    @staticmethod
    def _mint(
        monkeypatch: pytest.MonkeyPatch,
        *,
        signing_key: str,
        workspace_id: uuid.UUID,
        ttl_seconds: int = 60,
    ) -> str:
        _set_keys(monkeypatch, primary=signing_key, previous=())
        return mint_executor_token(
            workspace_id=workspace_id,
            user_id=None,
            wf_id="wf-1",
            wf_exec_id="run-1",
            ttl_seconds=ttl_seconds,
        )

    def test_signs_with_primary_and_verifies_current_and_previous(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace_id = uuid.uuid4()
        token_prev = self._mint(
            monkeypatch, signing_key=PREVIOUS_KEY, workspace_id=workspace_id
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        token_curr = mint_executor_token(
            workspace_id=workspace_id,
            user_id=None,
            wf_id="wf-1",
            wf_exec_id="run-1",
            ttl_seconds=60,
        )

        # Outbound mint signs with primary only.
        jwt.decode(
            token_curr,
            PRIMARY_KEY,
            algorithms=["HS256"],
            audience="tracecat-api",
            issuer="tracecat-executor",
        )
        with pytest.raises(jwt.InvalidSignatureError):
            jwt.decode(
                token_curr,
                PREVIOUS_KEY,
                algorithms=["HS256"],
                audience="tracecat-api",
                issuer="tracecat-executor",
            )

        assert verify_executor_token(token_curr).workspace_id == workspace_id
        assert verify_executor_token(token_prev).workspace_id == workspace_id

    @pytest.mark.parametrize("signing_key", [PRIMARY_KEY, PREVIOUS_KEY])
    def test_rejects_expired_token(
        self, monkeypatch: pytest.MonkeyPatch, signing_key: str
    ) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=signing_key,
            workspace_id=uuid.uuid4(),
            ttl_seconds=-10,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid executor token") as exc_info:
            verify_executor_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.ExpiredSignatureError)

    def test_rejects_wrong_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = self._mint(
            monkeypatch, signing_key=WRONG_KEY, workspace_id=uuid.uuid4()
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid executor token") as exc_info:
            verify_executor_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.InvalidSignatureError)


class TestMcpTokenRotation:
    @staticmethod
    def _mint(
        monkeypatch: pytest.MonkeyPatch,
        *,
        signing_key: str,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        session_id: uuid.UUID,
        ttl_seconds: int = 60,
    ) -> str:
        _set_keys(monkeypatch, primary=signing_key, previous=())
        return mint_mcp_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            allowed_actions=["core.http_request"],
            session_id=session_id,
            registry_lock=_registry_lock(),
            ttl_seconds=ttl_seconds,
        )

    def test_verifies_current_and_previous_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace_id, organization_id, session_id = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        token_prev = self._mint(
            monkeypatch,
            signing_key=PREVIOUS_KEY,
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        token_curr = mint_mcp_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            allowed_actions=["core.http_request"],
            session_id=session_id,
            registry_lock=_registry_lock(),
            ttl_seconds=60,
        )

        assert verify_mcp_token(token_curr).session_id == session_id
        assert verify_mcp_token(token_prev).session_id == session_id

    @pytest.mark.parametrize("signing_key", [PRIMARY_KEY, PREVIOUS_KEY])
    def test_rejects_expired_token(
        self, monkeypatch: pytest.MonkeyPatch, signing_key: str
    ) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=signing_key,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            ttl_seconds=-10,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid MCP token") as exc_info:
            verify_mcp_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.ExpiredSignatureError)

    def test_rejects_wrong_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=WRONG_KEY,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid MCP token") as exc_info:
            verify_mcp_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.InvalidSignatureError)


class TestLlmTokenRotation:
    @staticmethod
    def _mint(
        monkeypatch: pytest.MonkeyPatch,
        *,
        signing_key: str,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        session_id: uuid.UUID,
        ttl_seconds: int = 60,
    ) -> str:
        _set_keys(monkeypatch, primary=signing_key, previous=())
        return mint_llm_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
            model="gpt-5",
            provider="openai",
            ttl_seconds=ttl_seconds,
        )

    def test_verifies_current_and_previous_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace_id, organization_id, session_id = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        token_prev = self._mint(
            monkeypatch,
            signing_key=PREVIOUS_KEY,
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        token_curr = mint_llm_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
            model="gpt-5",
            provider="openai",
            ttl_seconds=60,
        )

        assert verify_llm_token(token_curr).session_id == session_id
        assert verify_llm_token(token_prev).session_id == session_id

    @pytest.mark.parametrize("signing_key", [PRIMARY_KEY, PREVIOUS_KEY])
    def test_rejects_expired_token(
        self, monkeypatch: pytest.MonkeyPatch, signing_key: str
    ) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=signing_key,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            ttl_seconds=-10,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid LLM token") as exc_info:
            verify_llm_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.ExpiredSignatureError)

    def test_rejects_wrong_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=WRONG_KEY,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid LLM token") as exc_info:
            verify_llm_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.InvalidSignatureError)


class TestAgentOtelTokenRotation:
    @staticmethod
    def _mint(
        monkeypatch: pytest.MonkeyPatch,
        *,
        signing_key: str,
        workspace_id: uuid.UUID,
        organization_id: uuid.UUID,
        session_id: uuid.UUID,
        ttl_seconds: int = 60,
    ) -> str:
        _set_keys(monkeypatch, primary=signing_key, previous=())
        return mint_agent_otel_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
            ttl_seconds=ttl_seconds,
        )

    def test_verifies_current_and_previous_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace_id, organization_id, session_id = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        token_prev = self._mint(
            monkeypatch,
            signing_key=PREVIOUS_KEY,
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        token_curr = mint_agent_otel_token(
            workspace_id=workspace_id,
            organization_id=organization_id,
            session_id=session_id,
            ttl_seconds=60,
        )

        assert verify_agent_otel_token(token_curr).session_id == session_id
        assert verify_agent_otel_token(token_prev).session_id == session_id

    @pytest.mark.parametrize("signing_key", [PRIMARY_KEY, PREVIOUS_KEY])
    def test_rejects_expired_token(
        self, monkeypatch: pytest.MonkeyPatch, signing_key: str
    ) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=signing_key,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
            ttl_seconds=-10,
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid Agent OTel token") as exc_info:
            verify_agent_otel_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.ExpiredSignatureError)

    def test_rejects_wrong_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = self._mint(
            monkeypatch,
            signing_key=WRONG_KEY,
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            session_id=uuid.uuid4(),
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ValueError, match="Invalid Agent OTel token") as exc_info:
            verify_agent_otel_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.InvalidSignatureError)


class TestChannelLinkTokenRotation:
    @staticmethod
    def _mint_link(
        monkeypatch: pytest.MonkeyPatch,
        *,
        signing_key: str,
        organization_id: uuid.UUID,
        workspace_id: uuid.UUID,
        bot_id: uuid.UUID,
        ttl: timedelta = timedelta(minutes=10),
    ) -> str:
        _set_keys(monkeypatch, primary=signing_key, previous=())
        monkeypatch.setattr(channel_user_tokens, "LINK_TOKEN_TTL", ttl)
        return mint_link_token(
            organization_id=organization_id,
            workspace_id=workspace_id,
            bot_id=bot_id,
            identity=ChannelIdentity("slack", "T0000TEST", "U0000TEST"),
            interaction_id="interaction-1",
        )

    def test_verifies_current_and_previous_keys_including_sign_in_state(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        organization_id, workspace_id, bot_id, user_id = (
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
            uuid.uuid4(),
        )
        link_prev = self._mint_link(
            monkeypatch,
            signing_key=PREVIOUS_KEY,
            organization_id=organization_id,
            workspace_id=workspace_id,
            bot_id=bot_id,
        )
        state_prev = mint_sign_in_state(link_token=link_prev, user_id=user_id)

        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))
        link_curr = mint_link_token(
            organization_id=organization_id,
            workspace_id=workspace_id,
            bot_id=bot_id,
            identity=ChannelIdentity("slack", "T0000TEST", "U0000TEST"),
            interaction_id="interaction-2",
        )
        # Sign-in state minted under primary key wrapping a link token minted under previous key.
        state_mixed = mint_sign_in_state(link_token=link_prev, user_id=user_id)

        assert read_link_token(link_curr).organization_id == organization_id
        assert read_link_token(link_prev).organization_id == organization_id
        assert read_sign_in_state(state_prev).user_id == user_id
        assert read_sign_in_state(state_mixed).user_id == user_id

    @pytest.mark.parametrize("signing_key", [PRIMARY_KEY, PREVIOUS_KEY])
    def test_rejects_expired_link_token(
        self, monkeypatch: pytest.MonkeyPatch, signing_key: str
    ) -> None:
        token = self._mint_link(
            monkeypatch,
            signing_key=signing_key,
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            bot_id=uuid.uuid4(),
            ttl=timedelta(seconds=-10),
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ChannelLinkInvalid) as exc_info:
            read_link_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.ExpiredSignatureError)

    def test_rejects_wrong_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = self._mint_link(
            monkeypatch,
            signing_key=WRONG_KEY,
            organization_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            bot_id=uuid.uuid4(),
        )
        _set_keys(monkeypatch, primary=PRIMARY_KEY, previous=(PREVIOUS_KEY,))

        with pytest.raises(ChannelLinkInvalid) as exc_info:
            read_link_token(token)
        assert isinstance(exc_info.value.__cause__, jwt.InvalidSignatureError)
