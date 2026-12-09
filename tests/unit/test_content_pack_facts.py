from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from tracecat.content_pack.facts import ContentPackFactsService, _fingerprint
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


def test_oauth_fingerprint_changes_with_expiry_and_encrypted_token() -> None:
    connection = next(
        connection
        for connection in load_manifest().connections
        if any(isinstance(auth, OAuthAuth) for auth in connection.auth)
    )
    auth = next(auth for auth in connection.auth if isinstance(auth, OAuthAuth))
    expiry = datetime(2025, 1, 1, tzinfo=UTC)
    token_digest = hashlib.sha256(b"encrypted-token-one").digest()
    baseline = {
        auth.provider_id: (
            "integration-id",
            IntegrationStatus.CONNECTED,
            expiry,
            token_digest,
        )
    }
    changed_token = {
        auth.provider_id: (
            "integration-id",
            IntegrationStatus.CONNECTED,
            expiry,
            hashlib.sha256(b"encrypted-token-two").digest(),
        )
    }
    changed_expiry = {
        auth.provider_id: (
            "integration-id",
            IntegrationStatus.CONNECTED,
            expiry + timedelta(seconds=1),
            token_digest,
        )
    }

    baseline_fingerprint = _fingerprint(connection, {}, baseline, {})

    assert _fingerprint(connection, {}, changed_token, {}) != baseline_fingerprint
    assert _fingerprint(connection, {}, changed_expiry, {}) != baseline_fingerprint
