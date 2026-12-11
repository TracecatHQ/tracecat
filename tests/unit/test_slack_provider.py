"""Pure unit tests for the Slack OAuth provider."""

from urllib.parse import parse_qs, urlsplit

import pytest

from tracecat.integrations.providers.slack.oauth import SlackOAuthProvider


@pytest.mark.anyio
async def test_slack_authorization_url_comma_joins_user_scopes() -> None:
    provider = SlackOAuthProvider(
        client_id="client-id",
        client_secret="client-secret",
        scopes=["admin", "admin.users:read"],
    )

    url, _ = await provider.get_authorization_url("state")

    query = parse_qs(urlsplit(url).query)
    assert query["user_scope"] == ["admin,admin.users:read"]
    assert "scope" not in query


@pytest.mark.anyio
async def test_slack_authorization_url_single_default_scope() -> None:
    provider = SlackOAuthProvider(client_id="client-id", client_secret="client-secret")

    url, _ = await provider.get_authorization_url("state")

    assert parse_qs(urlsplit(url).query)["user_scope"] == ["search:read"]
