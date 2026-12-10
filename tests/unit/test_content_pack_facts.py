from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from tracecat.content_pack import facts as facts_module
from tracecat.content_pack.facts import (
    ContentPackFactsService,
    OAuthIntegrationFingerprint,
    _fingerprint,
)
from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.types import OAuthAuth
from tracecat.integrations.enums import IntegrationStatus

pytestmark = pytest.mark.usefixtures("fixture_content_pack_dir")


@pytest.mark.anyio
async def test_variable_keys_ignore_none_and_whitespace_only_values() -> None:
    session = AsyncMock()
    result = MagicMock()
    result.tuples.return_value = [
        (
            "crowdstrike",
            {
                "configured": " value ",
                "whitespace": " \t ",
                "empty": "",
                "unset": None,
                "zero": 0,
                "false": False,
            },
        )
    ]
    session.execute.return_value = result
    service = cast(
        ContentPackFactsService,
        SimpleNamespace(session=session, workspace_id=uuid.uuid4()),
    )

    set_keys = await ContentPackFactsService._set_variable_keys(
        service, {"crowdstrike"}
    )

    assert set_keys == {"crowdstrike": frozenset({"configured", "zero", "false"})}


@pytest.mark.anyio
async def test_populated_secret_keys_ignore_none_and_whitespace_only_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SecretValue:
        def __init__(self, value: str | None) -> None:
            self.value = value

        def get_secret_value(self) -> str | None:
            return self.value

    class _SecretsService:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def decrypt_keys(self, _encrypted_keys: bytes) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    key=key,
                    value=_SecretValue(value),
                )
                for key, value in [
                    ("configured", " value "),
                    ("whitespace", " \t "),
                    ("empty", ""),
                    ("unset", None),
                ]
            ]

    secret = SimpleNamespace(name="credentials", encrypted_keys=b"encrypted")
    result = MagicMock()
    result.scalars.return_value = [secret]
    session = AsyncMock()
    session.execute.return_value = result
    service = cast(
        ContentPackFactsService,
        SimpleNamespace(session=session, workspace_id=uuid.uuid4(), role=None),
    )
    monkeypatch.setattr(facts_module, "SecretsService", _SecretsService)
    monkeypatch.setattr(facts_module, "is_external_reference", lambda _secret: False)

    populated = await ContentPackFactsService._populated_secret_keys(
        service, {"credentials"}
    )

    assert populated == {"credentials": frozenset({"configured"})}


def test_oauth_fingerprint_changes_with_expiry_and_encrypted_token() -> None:
    connection = next(
        connection
        for connection in load_manifest().connections
        if any(isinstance(auth, OAuthAuth) for auth in connection.auth)
    )
    auth = next(auth for auth in connection.auth if isinstance(auth, OAuthAuth))
    expiry = datetime(2025, 1, 1, tzinfo=UTC)
    first = OAuthIntegrationFingerprint(
        integration_id="integration-a",
        status=IntegrationStatus.CONNECTED,
        expires_at=expiry,
        access_token_digest=hashlib.sha256(b"encrypted-token-one").digest(),
    )
    second = OAuthIntegrationFingerprint(
        integration_id="integration-b",
        status=IntegrationStatus.CONNECTED,
        expires_at=expiry + timedelta(seconds=1),
        access_token_digest=hashlib.sha256(b"encrypted-token-two").digest(),
    )
    baseline = {auth.provider_id: [second, first]}
    reordered = {auth.provider_id: [first, second]}
    changed_token = {
        auth.provider_id: [
            OAuthIntegrationFingerprint(
                integration_id=second.integration_id,
                status=second.status,
                expires_at=second.expires_at,
                access_token_digest=hashlib.sha256(b"encrypted-token-three").digest(),
            ),
            first,
        ]
    }
    changed_expiry = {
        auth.provider_id: [
            second,
            OAuthIntegrationFingerprint(
                integration_id=first.integration_id,
                status=first.status,
                expires_at=expiry + timedelta(seconds=2),
                access_token_digest=first.access_token_digest,
            ),
        ]
    }

    baseline_fingerprint = _fingerprint(connection, {}, baseline, {})

    assert _fingerprint(connection, {}, reordered, {}) == baseline_fingerprint
    assert _fingerprint(connection, {}, changed_token, {}) != baseline_fingerprint
    assert _fingerprint(connection, {}, changed_expiry, {}) != baseline_fingerprint


@pytest.mark.anyio
async def test_connection_fingerprints_group_oauth_rows_by_provider() -> None:
    connection = next(
        connection
        for connection in load_manifest().connections
        if any(isinstance(auth, OAuthAuth) for auth in connection.auth)
    )
    auth = next(auth for auth in connection.auth if isinstance(auth, OAuthAuth))
    expiry = datetime(2025, 1, 1, tzinfo=UTC)
    rows = [
        SimpleNamespace(
            id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            provider_id=auth.provider_id,
            status=IntegrationStatus.CONNECTED,
            expires_at=expiry,
            encrypted_access_token=b"encrypted-token-two",
        ),
        SimpleNamespace(
            id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            provider_id=auth.provider_id,
            status=IntegrationStatus.CONNECTED,
            expires_at=expiry,
            encrypted_access_token=b"encrypted-token-one",
        ),
    ]
    empty_rows = MagicMock()
    empty_rows.tuples.return_value = []
    integration_rows = MagicMock()
    integration_rows.scalars.return_value = rows
    session = AsyncMock()
    session.execute.side_effect = [empty_rows, integration_rows, empty_rows]
    service = cast(
        ContentPackFactsService,
        SimpleNamespace(session=session, workspace_id=uuid.uuid4()),
    )

    fingerprints = await ContentPackFactsService.connection_fingerprints(service)

    expected = _fingerprint(
        connection,
        {},
        {
            auth.provider_id: [
                OAuthIntegrationFingerprint(
                    integration_id=str(rows[1].id),
                    status=rows[1].status,
                    expires_at=rows[1].expires_at,
                    access_token_digest=hashlib.sha256(
                        rows[1].encrypted_access_token
                    ).digest(),
                ),
                OAuthIntegrationFingerprint(
                    integration_id=str(rows[0].id),
                    status=rows[0].status,
                    expires_at=rows[0].expires_at,
                    access_token_digest=hashlib.sha256(
                        rows[0].encrypted_access_token
                    ).digest(),
                ),
            ]
        },
        {},
    )
    assert fingerprints[connection.id] == expected
